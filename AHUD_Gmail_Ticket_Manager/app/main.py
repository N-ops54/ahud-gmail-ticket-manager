
import json
from pathlib import Path
from uuid import UUID
from datetime import datetime, timezone, timedelta

from fastapi import (
    FastAPI,
    Depends,
    Header,
    HTTPException,
    Request,
)
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from sqlalchemy.orm import Session
from sqlalchemy import select, desc, func, text

from .database import Base, engine, get_db
from .settings import settings
from .models import Ticket, Employee, TransferRequest, AuditLog
from .schemas import StatusUpdate, AssignRequest, TransferCreate, TransferDecision
from .gmail_service import fetch_messages
from .service import ingest_gmail_messages, seed_employees, sync_employees_from_ahud_prod, reassign_stale_tickets_to_ahud_prod
from .assignment import DEMO_EMPLOYEE_IDS, random_assign_ahud
from .ahud_auth import AhudUser, get_current_ahud_user, require_ahud_admin


# --------------------------------------------------
# DATABASE INITIALIZATION
# --------------------------------------------------

Base.metadata.create_all(bind=engine)
with engine.begin() as _conn:
    _conn.execute(text("ALTER TABLE email_tickets ADD COLUMN IF NOT EXISTS resolved_by_email VARCHAR(255);"))
    _conn.execute(text("ALTER TABLE email_tickets ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMPTZ;"))


# --------------------------------------------------
# SERVICE API KEY VALIDATION
# --------------------------------------------------

def require_service_key(x_service_key: str = Header(default="")):
    """
    Validate the internal service API key.

    In development mode, requests are allowed without a key.
    In production mode, a valid X-Service-Key header is required.
    """
    if settings.app_env == "production":
        if not settings.app_api_key or x_service_key != settings.app_api_key:
            raise HTTPException(
                status_code=401,
                detail="Invalid service key"
            )


# --------------------------------------------------
# FASTAPI APPLICATION
# --------------------------------------------------

app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    dependencies=[Depends(require_service_key)]
)

app.mount(
    "/static",
    StaticFiles(directory="static"),
    name="static"
)


# --------------------------------------------------
# TAT / SLA HELPERS (READ-ONLY COMPUTATION)
# --------------------------------------------------

SUMMARY_REVOKE_THRESHOLD_SECONDS = 2 * 3600   # 2 hours
DEFAULT_SLA_THRESHOLD_SECONDS = 5 * 3600      # 5 hours
AGEING_RATIO = 0.25                           # last 25% of threshold


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def compute_tat_metrics(t: Ticket, now: datetime | None = None) -> dict:
    """Compute read-only TAT & SLA metrics strictly from original received_at."""
    now_utc = _ensure_utc(now) or datetime.now(timezone.utc)
    received_utc = _ensure_utc(t.received_at) or now_utc

    is_info = (t.status == "informational") or (t.category_key == "information")
    if is_info:
        return {
            "tat_excluded": True,
            "tat_threshold_hours": None,
            "tat_threshold_seconds": None,
            "tat_elapsed_seconds": None,
            "tat_remaining_seconds": None,
            "tat_overdue_by_seconds": None,
            "tat_stopped": True,
            "tat_end_at": None,
            "sla_status": "informational",
            "sla_label": "Excluded (Info)",
            "resolved_within_sla": None,
        }

    is_summary_revoke = t.category_key == "summary_revoke"
    threshold_seconds = (
        SUMMARY_REVOKE_THRESHOLD_SECONDS
        if is_summary_revoke
        else DEFAULT_SLA_THRESHOLD_SECONDS
    )
    threshold_hours = 2 if is_summary_revoke else 5

    if t.status == "resolved":
        end_dt = (
            _ensure_utc(t.resolved_at)
            or _ensure_utc(t.last_message_at)
            or _ensure_utc(t.updated_at)
            or now_utc
        )
        elapsed_seconds = max(0, int((end_dt - received_utc).total_seconds()))
        within = elapsed_seconds <= threshold_seconds
        return {
            "tat_excluded": False,
            "tat_threshold_hours": threshold_hours,
            "tat_threshold_seconds": threshold_seconds,
            "tat_elapsed_seconds": elapsed_seconds,
            "tat_remaining_seconds": max(0, threshold_seconds - elapsed_seconds),
            "tat_overdue_by_seconds": max(0, elapsed_seconds - threshold_seconds),
            "tat_stopped": True,
            "tat_end_at": end_dt.isoformat(),
            "sla_status": "resolved",
            "sla_label": "Resolved within SLA" if within else "Resolved after SLA",
            "resolved_within_sla": within,
        }

    elapsed_seconds = max(0, int((now_utc - received_utc).total_seconds()))
    remaining_seconds = threshold_seconds - elapsed_seconds
    overdue_by = max(0, elapsed_seconds - threshold_seconds)

    if elapsed_seconds > threshold_seconds:
        sla_status = "overdue"
        sla_label = "Overdue"
    elif remaining_seconds <= int(threshold_seconds * AGEING_RATIO):
        sla_status = "ageing"
        sla_label = "Ageing (Near SLA)"
    else:
        sla_status = "within_sla"
        sla_label = "Within SLA"

    return {
        "tat_excluded": False,
        "tat_threshold_hours": threshold_hours,
        "tat_threshold_seconds": threshold_seconds,
        "tat_elapsed_seconds": elapsed_seconds,
        "tat_remaining_seconds": max(0, remaining_seconds),
        "tat_overdue_by_seconds": overdue_by,
        "tat_stopped": False,
        "tat_end_at": None,
        "sla_status": sla_status,
        "sla_label": sla_label,
        "resolved_within_sla": None,
    }


def _avg_or_none(values: list[int]) -> int | None:
    if not values:
        return None
    return int(round(sum(values) / len(values)))


# --------------------------------------------------
# TICKET SERIALIZATION
# --------------------------------------------------

def _overdue_cutoff() -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=settings.overdue_hours)


def ticket_dict(t, db, now: datetime | None = None):
    emp = db.get(Employee, t.assignee_id) if t.assignee_id else None
    tat = compute_tat_metrics(t, now=now)
    is_overdue = tat["sla_status"] == "overdue"

    return {
        "ticket_uuid": str(t.ticket_uuid),
        "provider": t.provider,
        "provider_thread_id": t.provider_thread_id,
        "provider_message_id": t.provider_message_id,
        "subject": t.subject,
        "sender": t.sender,
        "received_at": t.received_at.isoformat(),
        "category_key": t.category_key,
        "category_name": t.category_name,
        "status": t.status,
        "is_overdue": is_overdue,
        "resolution_mode": t.resolution_mode,
        "assignee_id": t.assignee_id,
        "assignee_name": emp.display_name if emp else "Unassigned",
        "last_message_at": t.last_message_at.isoformat(),
        "last_reply_excerpt": t.last_reply_excerpt,
        "resolved_by_email": t.resolved_by_email,
        "resolved_at": t.resolved_at.isoformat() if t.resolved_at else None,
        "auto_resolution_reason": t.auto_resolution_reason,
        "email_data": t.email_data,
        **tat,
    }


# --------------------------------------------------
# STARTUP
# --------------------------------------------------

@app.on_event("startup")
def startup():
    with next(get_db()) as db:
        seed_employees(db, settings.dev_employees)
        reassign_stale_tickets_to_ahud_prod(db)


# --------------------------------------------------
# HOME PAGE
# --------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def home():
    return Path("static/index.html").read_text(encoding="utf-8")


# --------------------------------------------------
# HEALTH CHECK
# --------------------------------------------------

@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "service": settings.app_name
    }


@app.get("/api/me")
def get_me(current_user: AhudUser = Depends(get_current_ahud_user)):
    return {
        "username": current_user.username,
        "email": current_user.email,
        "role": current_user.role,
        "is_admin": current_user.is_admin,
    }


def _assert_ticket_access(ticket: Ticket, current_user: AhudUser) -> None:
    if current_user.is_admin:
        return
    if ticket.assignee_id not in current_user.assignee_ids:
        raise HTTPException(
            status_code=403,
            detail="You can only view or update tickets assigned to you.",
        )


@app.post("/api/employees/sync-ahud")
def sync_ahud_employees(
    payload: dict,
    db: Session = Depends(get_db),
    _current_user: AhudUser = Depends(get_current_ahud_user),
):
    prod_synced = sync_employees_from_ahud_prod(db)
    if prod_synced > 0:
        inactive_ids = {
            e.employee_id
            for e in db.scalars(select(Employee).where(Employee.active == False)).all()  # noqa: E712
        } | DEMO_EMPLOYEE_IDS
        stale_tickets = db.scalars(
            select(Ticket).where(
                Ticket.status != "informational",
                Ticket.assignee_id.in_(inactive_ids),
            )
        ).all()
        for ticket in stale_tickets:
            ticket.assignee_id = None
            ticket.assigned_at = None
            random_assign_ahud(db, ticket, actor_id="ahud-sync")
        if stale_tickets:
            db.commit()
        return {"synced": prod_synced, "source": "hpl_prod", "reassigned": len(stale_tickets)}
    return {"synced": 0, "source": "hpl_prod_unavailable"}


# --------------------------------------------------
# DASHBOARD
# --------------------------------------------------

@app.get("/api/dashboard")
def dashboard(
    db: Session = Depends(get_db),
    current_user: AhudUser = Depends(get_current_ahud_user),
):
    now_utc = datetime.now(timezone.utc)
    scope_filters = [] if current_user.is_admin else [Ticket.assignee_id.in_(current_user.assignee_ids)]

    scoped_tickets = db.scalars(
        select(Ticket)
        .where(*scope_filters)
        .order_by(desc(Ticket.received_at))
    ).all()

    total = 0
    assigned_count = 0
    open_count = 0
    resolved = 0
    informational_count = 0
    overdue_count = 0
    ageing_count = 0
    within_sla_count = 0
    unassigned_count = 0
    summary_revoke_overdue = 0
    actionable_tat_values: list[int] = []
    oldest_open_ticket: Ticket | None = None
    oldest_open_elapsed: int | None = None
    cat_counts: dict[str, int] = {}

    for t in scoped_tickets:
        cat_counts[t.category_name] = cat_counts.get(t.category_name, 0) + 1
        tat = compute_tat_metrics(t, now=now_utc)
        if tat["tat_excluded"]:
            informational_count += 1
            continue

        total += 1
        if t.assignee_id:
            assigned_count += 1
        if t.status == "open":
            open_count += 1
            if not t.assignee_id:
                unassigned_count += 1
            if tat["sla_status"] == "overdue":
                overdue_count += 1
                if t.category_key == "summary_revoke":
                    summary_revoke_overdue += 1
            elif tat["sla_status"] == "ageing":
                ageing_count += 1
            else:
                within_sla_count += 1

            elapsed = tat["tat_elapsed_seconds"]
            if elapsed is not None and (oldest_open_elapsed is None or elapsed > oldest_open_elapsed):
                oldest_open_elapsed = elapsed
                oldest_open_ticket = t
        elif t.status == "resolved":
            resolved += 1

        if tat["tat_elapsed_seconds"] is not None:
            actionable_tat_values.append(tat["tat_elapsed_seconds"])

    categories = [{"name": n, "count": c} for n, c in sorted(cat_counts.items(), key=lambda x: (-x[1], x[0]))]
    latest = scoped_tickets[:8]

    employees_workload = []
    team_avg_open = 0.0
    if current_user.is_admin:
        all_emps = db.scalars(select(Employee).order_by(Employee.display_name)).all()
        emp_by_id = {e.employee_id: e for e in all_emps}

        buckets: dict[str, dict] = {}
        for e in all_emps:
            if not e.active and e.employee_id in DEMO_EMPLOYEE_IDS:
                continue
            if e.employee_id in DEMO_EMPLOYEE_IDS:
                continue
            buckets[e.employee_id] = {
                "employee_id": e.employee_id,
                "display_name": e.display_name,
                "active": e.active,
                "assigned": 0,
                "open": 0,
                "resolved": 0,
                "overdue": 0,
                "ageing": 0,
                "tat_values": [],
                "oldest_open_ticket_uuid": None,
                "oldest_open_subject": None,
                "oldest_open_received_at": None,
                "oldest_open_elapsed_seconds": None,
            }

        for t in scoped_tickets:
            tat = compute_tat_metrics(t, now=now_utc)
            if tat["tat_excluded"]:
                continue

            eid = t.assignee_id or "__unassigned__"
            if eid not in buckets:
                emp_obj = emp_by_id.get(eid) if eid != "__unassigned__" else None
                buckets[eid] = {
                    "employee_id": eid,
                    "display_name": emp_obj.display_name if emp_obj else ("Unassigned" if eid == "__unassigned__" else eid),
                    "active": emp_obj.active if emp_obj else False,
                    "assigned": 0,
                    "open": 0,
                    "resolved": 0,
                    "overdue": 0,
                    "ageing": 0,
                    "tat_values": [],
                    "oldest_open_ticket_uuid": None,
                    "oldest_open_subject": None,
                    "oldest_open_received_at": None,
                    "oldest_open_elapsed_seconds": None,
                }

            b = buckets[eid]
            b["assigned"] += 1
            if tat["tat_elapsed_seconds"] is not None:
                b["tat_values"].append(tat["tat_elapsed_seconds"])

            if t.status == "open":
                b["open"] += 1
                if tat["sla_status"] == "overdue":
                    b["overdue"] += 1
                elif tat["sla_status"] == "ageing":
                    b["ageing"] += 1
                elapsed = tat["tat_elapsed_seconds"]
                if elapsed is not None and (
                    b["oldest_open_elapsed_seconds"] is None
                    or elapsed > b["oldest_open_elapsed_seconds"]
                ):
                    b["oldest_open_elapsed_seconds"] = elapsed
                    b["oldest_open_ticket_uuid"] = str(t.ticket_uuid)
                    b["oldest_open_subject"] = t.subject
                    b["oldest_open_received_at"] = t.received_at.isoformat()
            elif t.status == "resolved":
                b["resolved"] += 1

        active_buckets = [
            b for eid, b in buckets.items()
            if eid != "__unassigned__" and b["active"]
        ]
        total_active_open = sum(b["open"] for b in active_buckets)
        team_avg_open = (
            round(total_active_open / len(active_buckets), 1)
            if active_buckets
            else 0.0
        )

        for eid, b in buckets.items():
            # Hide inactive employees with zero tickets to reduce clutter.
            if eid != "__unassigned__" and not b["active"] and b["assigned"] == 0:
                continue
            imbalance = "balanced"
            if eid != "__unassigned__" and b["active"] and len(active_buckets) >= 2 and total_active_open >= 2:
                diff = b["open"] - team_avg_open
                if b["open"] >= team_avg_open + max(2.0, team_avg_open * 0.5):
                    imbalance = "high"
                elif b["open"] <= team_avg_open - max(2.0, team_avg_open * 0.5):
                    imbalance = "low"
                elif diff >= 1.5 and b["overdue"] >= 2:
                    imbalance = "high"

            employees_workload.append({
                "employee_id": b["employee_id"],
                "display_name": b["display_name"],
                "active": b["active"],
                "assigned": b["assigned"],
                "open": b["open"],
                "resolved": b["resolved"],
                "overdue": b["overdue"],
                "ageing": b["ageing"],
                "avg_tat_seconds": _avg_or_none(b["tat_values"]),
                "oldest_open_ticket_uuid": b["oldest_open_ticket_uuid"],
                "oldest_open_subject": b["oldest_open_subject"],
                "oldest_open_received_at": b["oldest_open_received_at"],
                "oldest_open_elapsed_seconds": b["oldest_open_elapsed_seconds"],
                "imbalance_status": imbalance,
            })

        employees_workload.sort(
            key=lambda x: (
                0 if x["employee_id"] != "__unassigned__" else 1,
                -x["overdue"],
                -x["open"],
                x["display_name"].lower(),
            )
        )

    return {
        "total": total,
        "assigned": assigned_count,
        "open": open_count,
        "resolved": resolved,
        "informational": informational_count if current_user.is_admin else 0,
        "overdue": overdue_count,
        "overdue_hours": settings.overdue_hours,
        "ageing": ageing_count,
        "within_sla": within_sla_count,
        "unassigned": unassigned_count,
        "summary_revoke_overdue": summary_revoke_overdue,
        "avg_tat_seconds": _avg_or_none(actionable_tat_values),
        "oldest_open_received_at": oldest_open_ticket.received_at.isoformat() if oldest_open_ticket else None,
        "oldest_open_elapsed_seconds": oldest_open_elapsed,
        "oldest_open_subject": oldest_open_ticket.subject if oldest_open_ticket else None,
        "resolution_rate": round(resolved * 100 / total) if total else 0,
        "categories": categories,
        "latest": [ticket_dict(t, db, now=now_utc) for t in latest],
        "employees_workload": employees_workload,
        "team_avg_open": team_avg_open,
        "server_time": now_utc.isoformat(),
        "scope": "all" if current_user.is_admin else "assigned",
    }


# --------------------------------------------------
# LIST TICKETS
# --------------------------------------------------

@app.get("/api/tickets")
def list_tickets(
    status: str = "all",
    category: str = "all",
    assignee: str = "all",
    q: str = "",
    limit: int = 200,
    db: Session = Depends(get_db),
    current_user: AhudUser = Depends(get_current_ahud_user),
):

    stmt = (
        select(Ticket)
        .order_by(desc(Ticket.received_at))
        .limit(min(limit, 500))
    )

    if not current_user.is_admin:
        stmt = stmt.where(Ticket.assignee_id.in_(current_user.assignee_ids))
    elif assignee == "__unassigned__" or assignee == "unassigned":
        stmt = stmt.where(Ticket.assignee_id.is_(None))
    elif assignee != "all":
        stmt = stmt.where(Ticket.assignee_id == assignee)

    if status == "assigned":
        stmt = stmt.where(
            Ticket.status != "informational",
            Ticket.assignee_id.is_not(None),
        )
    elif status == "overdue":
        stmt = stmt.where(
            Ticket.status == "open",
            Ticket.received_at < _overdue_cutoff(),
        )
    elif status != "all":
        stmt = stmt.where(Ticket.status == status)

    if category != "all":
        stmt = stmt.where(Ticket.category_key == category)

    if q:
        stmt = stmt.where(
            Ticket.subject.ilike(f"%{q}%")
            | Ticket.sender.ilike(f"%{q}%")
            | Ticket.provider_thread_id.ilike(f"%{q}%")
        )

    now_utc = datetime.now(timezone.utc)
    return [
        ticket_dict(t, db, now=now_utc)
        for t in db.scalars(stmt).all()
    ]


# --------------------------------------------------
# GET SINGLE TICKET
# --------------------------------------------------

@app.get("/api/tickets/{ticket_uuid}")
def get_ticket(
    ticket_uuid: UUID,
    db: Session = Depends(get_db),
    current_user: AhudUser = Depends(get_current_ahud_user),
):

    t = db.get(Ticket, ticket_uuid)

    if not t:
        raise HTTPException(
            status_code=404,
            detail="Ticket not found"
        )

    _assert_ticket_access(t, current_user)
    return ticket_dict(t, db)


# --------------------------------------------------
# GMAIL SYNC
# --------------------------------------------------

@app.post(
    "/api/sync/gmail",
    dependencies=[Depends(require_service_key)]
)
def sync_gmail(
    db: Session = Depends(get_db),
    _current_user: AhudUser = Depends(get_current_ahud_user),
):

    try:
        messages = fetch_messages()
        result = ingest_gmail_messages(db, messages)
        return result

    except Exception as e:
        raise HTTPException(
            status_code=502,
            detail=f"Gmail sync failed: {e}"
        )


# --------------------------------------------------
# UPDATE TICKET STATUS
# --------------------------------------------------

@app.patch("/api/tickets/{ticket_uuid}/status")
def update_status(
    ticket_uuid: UUID,
    payload: StatusUpdate,
    db: Session = Depends(get_db),
    current_user: AhudUser = Depends(get_current_ahud_user),
):

    t = db.get(Ticket, ticket_uuid)

    if not t:
        raise HTTPException(
            status_code=404,
            detail="Ticket not found"
        )

    _assert_ticket_access(t, current_user)
        
    if t.status == "informational":
        raise HTTPException(
            status_code=400,
            detail="Information emails do not require resolution."
        )


    if payload.status not in ("open", "resolved"):
        raise HTTPException(
            status_code=400,
            detail="status must be open or resolved"
        )

    actor = current_user.username if not current_user.is_admin else (payload.actor_id or current_user.username)
    resolver_email = (
        current_user.email
        if not current_user.is_admin
        else ((payload.resolved_by_email or payload.actor_id or current_user.email or "").strip() or None)
    )

    old = t.status
    t.status = payload.status
    if payload.status == "resolved":
        t.resolved_by_email = resolver_email
        t.resolved_at = datetime.now(timezone.utc)
    elif payload.status == "open":
        t.resolved_by_email = None
        t.resolved_at = None

    db.add(
        AuditLog(
            ticket_uuid=t.ticket_uuid,
            actor_id=actor,
            action="manual_status_change",
            old_value={"status": old},
            new_value={"status": t.status},
            reason=payload.reason
        )
    )

    db.commit()

    return ticket_dict(t, db)


# --------------------------------------------------
# MANUAL TICKET ASSIGNMENT
# --------------------------------------------------

@app.post("/api/tickets/{ticket_uuid}/assign")
def assign_ticket(
    ticket_uuid: UUID,
    payload: AssignRequest,
    db: Session = Depends(get_db),
    current_admin: AhudUser = Depends(require_ahud_admin),
):

    t = db.get(Ticket, ticket_uuid)
    emp = db.get(Employee, payload.employee_id)

    if not t or not emp or not emp.active:
        raise HTTPException(
            status_code=404,
            detail="Ticket or active employee not found"
        )

    old = t.assignee_id
    t.assignee_id = emp.employee_id
    t.assigned_at = datetime.now(timezone.utc)

    db.add(
        AuditLog(
            ticket_uuid=t.ticket_uuid,
            actor_id=payload.actor_id,
            action="manual_reassignment",
            old_value={"assignee_id": old},
            new_value={"assignee_id": emp.employee_id},
            reason=payload.reason
        )
    )

    db.commit()

    return ticket_dict(t, db)


# --------------------------------------------------
# CREATE TRANSFER REQUEST
# --------------------------------------------------

@app.post("/api/tickets/{ticket_uuid}/transfer-requests")
def create_transfer(
    ticket_uuid: UUID,
    payload: TransferCreate,
    db: Session = Depends(get_db),
    current_user: AhudUser = Depends(get_current_ahud_user),
):

    t = db.get(Ticket, ticket_uuid)

    if not t:
        raise HTTPException(
            status_code=404,
            detail="Ticket not found"
        )

    _assert_ticket_access(t, current_user)
    requester = current_user.username if not current_user.is_admin else (payload.requester_id or current_user.username)

    tr = TransferRequest(
        ticket_uuid=t.ticket_uuid,
        requester_id=requester,
        requested_employee_id=payload.requested_employee_id,
        reason=payload.reason
    )

    db.add(tr)
    db.commit()
    db.refresh(tr)

    return {
        "id": tr.id,
        "status": tr.status
    }


# --------------------------------------------------
# LIST TRANSFER REQUESTS
# --------------------------------------------------

@app.get("/api/transfer-requests")
def get_transfers(
    db: Session = Depends(get_db),
    _admin: AhudUser = Depends(require_ahud_admin),
):

    rows = db.scalars(
        select(TransferRequest)
        .order_by(desc(TransferRequest.created_at))
    ).all()

    return [
        {
            "id": r.id,
            "ticket_uuid": str(r.ticket_uuid),
            "requester_id": r.requester_id,
            "requested_employee_id": r.requested_employee_id,
            "reason": r.reason,
            "status": r.status
        }
        for r in rows
    ]


# --------------------------------------------------
# APPROVE OR REJECT TRANSFER REQUEST
# --------------------------------------------------

@app.post("/api/transfer-requests/{request_id}/decision")
def decide_transfer(
    request_id: int,
    payload: TransferDecision,
    db: Session = Depends(get_db),
    current_admin: AhudUser = Depends(require_ahud_admin),
):

    tr = db.get(TransferRequest, request_id)

    if not tr:
        raise HTTPException(
            status_code=404,
            detail="Transfer request not found"
        )

    if tr.status != "pending":
        raise HTTPException(
            status_code=409,
            detail="Request already decided"
        )

    if payload.decision not in ("approve", "reject"):
        raise HTTPException(
            status_code=400,
            detail="decision must be approve or reject"
        )

    t = db.get(Ticket, tr.ticket_uuid)

    if not t:
        raise HTTPException(
            status_code=404,
            detail="Ticket not found"
        )

    old = t.assignee_id

    if payload.decision == "approve":

        if not tr.requested_employee_id:
            raise HTTPException(
                status_code=400,
                detail="No target employee supplied"
            )

        emp = db.get(
            Employee,
            tr.requested_employee_id
        )

        if not emp or not emp.active:
            raise HTTPException(
                status_code=400,
                detail="Target employee is not active"
            )

        t.assignee_id = emp.employee_id
        t.assigned_at = datetime.now(timezone.utc)
        tr.status = "approved"

    else:
        tr.status = "rejected"

    tr.decided_by = payload.admin_id
    tr.decision_note = payload.note
    tr.decided_at = datetime.now(timezone.utc)

    db.add(
        AuditLog(
            ticket_uuid=t.ticket_uuid,
            actor_id=payload.admin_id,
            action=f"transfer_{tr.status}",
            old_value={"assignee_id": old},
            new_value={"assignee_id": t.assignee_id},
            reason=(tr.reason or "") + " " + (payload.note or "")
        )
    )

    db.commit()

    return {
        "id": tr.id,
        "status": tr.status,
        "assignee_id": t.assignee_id
    }


# --------------------------------------------------
# CATEGORY CONFIGURATION
# --------------------------------------------------

@app.get("/api/config/categories")
def categories(_current_user: AhudUser = Depends(get_current_ahud_user)):

    return json.loads(
        (Path("config") / "categories.json").read_text(
            encoding="utf-8"
        )
    )


# --------------------------------------------------
# EMPLOYEE LIST
# --------------------------------------------------

@app.get("/api/employees")
def employees(
    db: Session = Depends(get_db),
    _current_user: AhudUser = Depends(get_current_ahud_user),
):

    return [
        {
            "employee_id": e.employee_id,
            "display_name": e.display_name,
            "active": e.active
        }
        for e in db.scalars(
            select(Employee).order_by(Employee.display_name)
        ).all()
    ]
