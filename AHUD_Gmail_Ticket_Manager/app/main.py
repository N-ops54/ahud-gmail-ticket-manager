
import json
from pathlib import Path
from uuid import UUID
from datetime import datetime, timezone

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
from .service import ingest_gmail_messages, seed_employees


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
# TICKET SERIALIZATION
# --------------------------------------------------

def ticket_dict(t, db):
    emp = db.get(Employee, t.assignee_id) if t.assignee_id else None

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
        "resolution_mode": t.resolution_mode,
        "assignee_id": t.assignee_id,
        "assignee_name": emp.display_name if emp else "Unassigned",
        "last_message_at": t.last_message_at.isoformat(),
        "last_reply_excerpt": t.last_reply_excerpt,
        "resolved_by_email": t.resolved_by_email,
        "resolved_at": t.resolved_at.isoformat() if t.resolved_at else None,
        "email_data": t.email_data
    }


# --------------------------------------------------
# STARTUP
# --------------------------------------------------

@app.on_event("startup")
def startup():
    with next(get_db()) as db:
        seed_employees(db, settings.dev_employees)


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


@app.post("/api/employees/sync-ahud")
def sync_ahud_employees(payload: dict, db: Session = Depends(get_db)):
    users = payload.get("users") or []
    synced = 0
    active_ids = set()
    for u in users:
        if not isinstance(u, dict):
            continue
        if u.get("is_active") is False:
            continue
        uname = (u.get("username") or u.get("email") or "").strip()
        if not uname:
            continue
        emp_id = uname[:80]
        display = uname[:180]
        active_ids.add(emp_id)
        emp = db.get(Employee, emp_id)
        if emp is None:
            db.add(
                Employee(
                    employee_id=emp_id,
                    display_name=display,
                    active=True,
                    eligible_categories=[],
                )
            )
        else:
            emp.display_name = display
            emp.active = True
        synced += 1

    if synced > 0:
        for demo_id in ("E001", "E002", "E003"):
            if demo_id not in active_ids:
                demo = db.get(Employee, demo_id)
                if demo:
                    demo.active = False
        db.commit()

    return {"synced": synced}


# --------------------------------------------------
# DASHBOARD
# --------------------------------------------------

@app.get("/api/dashboard")
def dashboard(db: Session = Depends(get_db)):
    total = db.scalar(
        select(func.count()).select_from(Ticket)
        .where(Ticket.status != "informational")
    ) or 0

    open_count = db.scalar(
        select(func.count()).select_from(Ticket)
        .where(Ticket.status == "open")
    ) or 0

    resolved = db.scalar(
        select(func.count()).select_from(Ticket)
        .where(Ticket.status == "resolved")
    ) or 0

    categories = db.execute(
        select(Ticket.category_name, func.count())
        .group_by(Ticket.category_name)
    ).all()

    latest = db.scalars(
        select(Ticket).order_by(desc(Ticket.received_at)).limit(8)
    ).all()

    return {
        "total": total,
        "open": open_count,
        "resolved": resolved,
        "informational": db.scalar(
            select(func.count()).select_from(Ticket)
            .where(Ticket.status == "informational")
        ) or 0,
        "resolution_rate": round(resolved * 100 / total) if total else 0,
        "categories": [{"name": n, "count": c} for n, c in categories],
        "latest": [ticket_dict(t, db) for t in latest]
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
    db: Session = Depends(get_db)
):

    stmt = (
        select(Ticket)
        .order_by(desc(Ticket.received_at))
        .limit(min(limit, 500))
    )

    if status != "all":
        stmt = stmt.where(Ticket.status == status)

    if category != "all":
        stmt = stmt.where(Ticket.category_key == category)

    if assignee != "all":
        stmt = stmt.where(Ticket.assignee_id == assignee)

    if q:
        stmt = stmt.where(
            Ticket.subject.ilike(f"%{q}%")
        )

    return [
        ticket_dict(t, db)
        for t in db.scalars(stmt).all()
    ]


# --------------------------------------------------
# GET SINGLE TICKET
# --------------------------------------------------

@app.get("/api/tickets/{ticket_uuid}")
def get_ticket(
    ticket_uuid: UUID,
    db: Session = Depends(get_db)
):

    t = db.get(Ticket, ticket_uuid)

    if not t:
        raise HTTPException(
            status_code=404,
            detail="Ticket not found"
        )

    return ticket_dict(t, db)


# --------------------------------------------------
# GMAIL SYNC
# --------------------------------------------------

@app.post(
    "/api/sync/gmail",
    dependencies=[Depends(require_service_key)]
)
def sync_gmail(db: Session = Depends(get_db)):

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
    db: Session = Depends(get_db)
):

    t = db.get(Ticket, ticket_uuid)

    if not t:
        raise HTTPException(
            status_code=404,
            detail="Ticket not found"
        )
        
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

    old = t.status
    t.status = payload.status
    if payload.status == "resolved":
        t.resolved_by_email = (payload.resolved_by_email or payload.actor_id or "").strip() or None
        t.resolved_at = datetime.now(timezone.utc)
    elif payload.status == "open":
        t.resolved_by_email = None
        t.resolved_at = None

    db.add(
        AuditLog(
            ticket_uuid=t.ticket_uuid,
            actor_id=payload.actor_id,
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
    db: Session = Depends(get_db)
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
    db: Session = Depends(get_db)
):

    t = db.get(Ticket, ticket_uuid)

    if not t:
        raise HTTPException(
            status_code=404,
            detail="Ticket not found"
        )

    tr = TransferRequest(
        ticket_uuid=t.ticket_uuid,
        requester_id=payload.requester_id,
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
def get_transfers(db: Session = Depends(get_db)):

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
    db: Session = Depends(get_db)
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
def categories():

    return json.loads(
        (Path("config") / "categories.json").read_text(
            encoding="utf-8"
        )
    )


# --------------------------------------------------
# EMPLOYEE LIST
# --------------------------------------------------

@app.get("/api/employees")
def employees(db: Session = Depends(get_db)):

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
