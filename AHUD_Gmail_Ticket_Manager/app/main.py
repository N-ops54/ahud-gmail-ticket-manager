
import json
import logging
import threading
import calendar as py_calendar
from pathlib import Path
from uuid import UUID
from datetime import datetime, date, time as dt_time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import (
    BackgroundTasks,
    FastAPI,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    status as http_status,
)
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import select, desc, func, text

from .database import Base, SessionLocal, engine, get_db
from .settings import settings
from .models import Ticket, Employee, TransferRequest, AuditLog, GmailSyncJob, AssignmentExclusion
from .nim_summary import nim_settings, queue_summary, resume_pending_summaries
from .schemas import StatusUpdate, AssignRequest, TransferCreate, TransferDecision
from .gmail_service import fetch_messages
from .service import ingest_gmail_messages, seed_employees, sync_employees_from_ahud_prod, reassign_stale_tickets_to_ahud_prod
from .assignment import DEMO_EMPLOYEE_IDS, random_assign_ahud, is_admin_employee, _lock_assignment_exclusions
from .cache import app_cache, make_user_scope_key
from .ahud_auth import AhudUser, get_current_ahud_user, require_ahud_admin

logger = logging.getLogger("ahud.sync")


# --------------------------------------------------
# TIMEZONE HELPER
# --------------------------------------------------

def _get_app_tz():
    try:
        return ZoneInfo(settings.app_timezone)
    except (ZoneInfoNotFoundError, Exception):
        # Safe fallback for Windows environments without tzdata installed.
        return timezone(timedelta(hours=5, minutes=30))


APP_TZ = _get_app_tz()


# --------------------------------------------------
# DATABASE INITIALIZATION
# --------------------------------------------------

Base.metadata.create_all(bind=engine)
with engine.begin() as _conn:
    _conn.execute(text("ALTER TABLE email_tickets ADD COLUMN IF NOT EXISTS resolved_by_email VARCHAR(255);"))
    _conn.execute(text("ALTER TABLE email_tickets ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMPTZ;"))
    _conn.execute(text("ALTER TABLE email_tickets ADD COLUMN IF NOT EXISTS email_summary TEXT;"))
    _conn.execute(text("ALTER TABLE email_tickets ADD COLUMN IF NOT EXISTS summary_status VARCHAR(30) NOT NULL DEFAULT 'pending';"))
    _conn.execute(text("ALTER TABLE email_tickets ADD COLUMN IF NOT EXISTS summary_generated_at TIMESTAMPTZ;"))
    _conn.execute(text("ALTER TABLE email_tickets ADD COLUMN IF NOT EXISTS summary_model VARCHAR(255);"))
    _conn.execute(text("ALTER TABLE email_tickets ADD COLUMN IF NOT EXISTS summary_source_hash VARCHAR(64);"))
    _conn.execute(text("ALTER TABLE employees ADD COLUMN IF NOT EXISTS role VARCHAR(40) DEFAULT 'user';"))
    _conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ticket_received_at ON email_tickets (received_at);"))
    _conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ticket_assignee_status_received ON email_tickets (assignee_id, status, received_at);"))
    _conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ticket_open_received ON email_tickets (received_at ASC) WHERE status = 'open' AND category_key <> 'information';"))
    _conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ticket_category_status ON email_tickets (category_key, status);"))
    _conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ticket_last_message_at ON email_tickets (last_message_at DESC);"))
    _conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ticket_resolved_at ON email_tickets (resolved_at DESC) WHERE resolved_at IS NOT NULL;"))
    _conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ticket_assignee_received ON email_tickets (assignee_id, received_at DESC);"))
    _conn.execute(text("CREATE INDEX IF NOT EXISTS ix_employees_active ON employees (active, display_name);"))
    _conn.execute(text("CREATE TABLE IF NOT EXISTS assignment_exclusions (employee_id VARCHAR(80) PRIMARY KEY, excluded_by VARCHAR(80) NOT NULL, excluded_at TIMESTAMPTZ NOT NULL DEFAULT NOW());"))
    _conn.execute(text("CREATE INDEX IF NOT EXISTS ix_transfer_ticket_uuid ON transfer_requests (ticket_uuid);"))
    _conn.execute(text("CREATE INDEX IF NOT EXISTS ix_transfer_status_created ON transfer_requests (status, created_at DESC);"))
    _conn.execute(text("ALTER TABLE gmail_sync_jobs ADD COLUMN IF NOT EXISTS messages_scanned INTEGER NOT NULL DEFAULT 0;"))
    _conn.execute(text("CREATE INDEX IF NOT EXISTS ix_gmail_sync_jobs_created_at ON gmail_sync_jobs (created_at DESC);"))
    _conn.execute(text(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_gmail_sync_jobs_active "
        "ON gmail_sync_jobs ((1)) WHERE status IN ('queued', 'running');"
    ))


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

def _employee_name_map(db: Session) -> dict[str, str]:
    """Preload employee display names once per request to eliminate N+1 lookups."""
    rows = db.execute(select(Employee.employee_id, Employee.display_name)).all()
    return {eid: name for eid, name in rows}


def ticket_dict(
    t,
    db,
    now: datetime | None = None,
    emp_map: dict[str, str] | None = None,
    include_email_data: bool = True,
):
    if t.assignee_id:
        if emp_map is not None:
            assignee_name = emp_map.get(t.assignee_id, t.assignee_id)
        else:
            emp = db.get(Employee, t.assignee_id)
            assignee_name = emp.display_name if emp else "Unassigned"
    else:
        assignee_name = "Unassigned"

    tat = compute_tat_metrics(t, now=now)

    data = {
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
        "assignee_name": assignee_name,
        "last_message_at": t.last_message_at.isoformat(),
        "last_reply_excerpt": t.last_reply_excerpt if include_email_data else "",
        "resolved_by_email": t.resolved_by_email,
        "resolved_at": t.resolved_at.isoformat() if t.resolved_at else None,
        "auto_resolution_reason": t.auto_resolution_reason,
        "email_summary": t.email_summary,
        "summary_status": t.summary_status or "pending",
        "summary_generated_at": t.summary_generated_at.isoformat() if t.summary_generated_at else None,
        "summary_model": t.summary_model,
        **tat,
    }
    if include_email_data:
        data["email_data"] = t.email_data
    return data


# --------------------------------------------------
# STARTUP
# --------------------------------------------------

@app.on_event("startup")
def startup():
    with next(get_db()) as db:
        seed_employees(db, settings.dev_employees)
        reassign_stale_tickets_to_ahud_prod(db)
    resume_pending_summaries()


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
        all_emps = db.scalars(select(Employee)).all()
        emp_by_id = {e.employee_id: e for e in all_emps}
        # Only reassign demo/unassigned stale tickets; preserve historical admin assignments.
        demo_ids = {e.employee_id for e in all_emps if e.employee_id in DEMO_EMPLOYEE_IDS} | DEMO_EMPLOYEE_IDS
        stale_tickets = db.scalars(
            select(Ticket).where(
                Ticket.status != "informational",
                Ticket.assignee_id.in_(demo_ids),
            )
        ).all()
        reassigned = 0
        for ticket in stale_tickets:
            if ticket.assignee_id and is_admin_employee(emp_by_id.get(ticket.assignee_id)):
                continue
            ticket.assignee_id = None
            ticket.assigned_at = None
            if random_assign_ahud(db, ticket, actor_id="ahud-sync"):
                reassigned += 1
        if reassigned:
            db.commit()
        app_cache.invalidate_all("ahud_employees_sync")
        return {"synced": prod_synced, "source": "hpl_prod", "reassigned": reassigned}
    return {"synced": 0, "source": "hpl_prod_unavailable"}


# --------------------------------------------------
# DASHBOARD
# --------------------------------------------------

@app.get("/api/dashboard")
def dashboard(
    db: Session = Depends(get_db),
    current_user: AhudUser = Depends(get_current_ahud_user),
):
    cache_key = f"dashboard:{make_user_scope_key(current_user)}"

    def _compute():
        now_utc = datetime.now(timezone.utc)
        scope_filters = [] if current_user.is_admin else [Ticket.assignee_id.in_(current_user.assignee_ids)]

        scoped_tickets = db.scalars(
            select(Ticket)
            .where(*scope_filters)
            .order_by(desc(Ticket.received_at))
        ).all()

        total = 0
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
                if e.employee_id in DEMO_EMPLOYEE_IDS:
                    continue
                if is_admin_employee(e) or not e.active:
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

        latest_emp_map = _employee_name_map(db)
        return {
            "total": total,
            "open": open_count,
            "resolved": resolved,
            "informational": informational_count if current_user.is_admin else 0,
            "overdue": overdue_count,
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
            "latest": [ticket_dict(t, db, now=now_utc, emp_map=latest_emp_map, include_email_data=False) for t in latest],
            "employees_workload": employees_workload,
            "team_avg_open": team_avg_open,
            "server_time": now_utc.isoformat(),
            "timezone": settings.app_timezone,
            "scope": "all" if current_user.is_admin else "assigned",
        }

    return app_cache.get_or_compute(cache_key, _compute)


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

    cache_key = (
        f"tickets:{make_user_scope_key(current_user)}:"
        f"s={status}|c={category}|a={assignee}|q={q}|l={min(limit, 500)}"
    )

    def _compute():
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

        if status != "all":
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
        emp_map = _employee_name_map(db)
        return [
            ticket_dict(t, db, now=now_utc, emp_map=emp_map, include_email_data=False)
            for t in db.scalars(stmt).all()
        ]

    return app_cache.get_or_compute(cache_key, _compute)


# --------------------------------------------------
# CALENDAR SUMMARY (NO EMAIL BODIES, ROLE-SCOPED)
# --------------------------------------------------

def _parse_month_bounds(month_str: str | None) -> tuple[str, datetime, datetime]:
    now_local = datetime.now(APP_TZ)
    if not month_str:
        year, month = now_local.year, now_local.month
    else:
        try:
            parts = month_str.strip().split("-")
            year, month = int(parts[0]), int(parts[1])
            if not (1 <= month <= 12 and 2000 <= year <= 2100):
                raise ValueError("out of range")
        except Exception:
            raise HTTPException(status_code=400, detail="month must be in YYYY-MM format")

    last_day = py_calendar.monthrange(year, month)[1]
    start_local = datetime(year, month, 1, 0, 0, 0, tzinfo=APP_TZ)
    end_local = datetime(year, month, last_day, tzinfo=APP_TZ) + timedelta(days=1)
    return f"{year:04d}-{month:02d}", start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def _parse_date_utc_bounds(date_str: str, end_date_str: str | None = None) -> tuple[str, str, datetime, datetime]:
    try:
        d_start = date.fromisoformat(date_str.strip())
    except Exception:
        raise HTTPException(status_code=400, detail="date must be in YYYY-MM-DD format")
    if end_date_str:
        try:
            d_end = date.fromisoformat(end_date_str.strip())
        except Exception:
            raise HTTPException(status_code=400, detail="end_date must be in YYYY-MM-DD format")
        if d_end < d_start:
            d_start, d_end = d_end, d_start
    else:
        d_end = d_start

    start_local = datetime.combine(d_start, dt_time.min, tzinfo=APP_TZ)
    end_local = datetime.combine(d_end + timedelta(days=1), dt_time.min, tzinfo=APP_TZ)
    return d_start.isoformat(), d_end.isoformat(), start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


@app.get("/api/calendar/summary")
def calendar_summary(
    month: str = Query(default=""),
    db: Session = Depends(get_db),
    current_user: AhudUser = Depends(get_current_ahud_user),
):
    norm_month, start_utc, end_utc = _parse_month_bounds(month or None)
    cache_key = f"calendar_summary:{make_user_scope_key(current_user)}:m={norm_month}"

    def _compute():
        now_utc = datetime.now(timezone.utc)
        stmt = select(Ticket).where(
            Ticket.received_at >= start_utc,
            Ticket.received_at < end_utc,
        )
        if not current_user.is_admin:
            stmt = stmt.where(Ticket.assignee_id.in_(current_user.assignee_ids))

        tickets = db.scalars(stmt).all()
        days: dict[str, dict] = {}

        for t in tickets:
            tat = compute_tat_metrics(t, now=now_utc)
            local_day = (_ensure_utc(t.received_at) or now_utc).astimezone(APP_TZ).date().isoformat()
            bucket = days.setdefault(local_day, {
                "date": local_day,
                "total": 0,
                "open": 0,
                "resolved": 0,
                "ageing": 0,
                "overdue": 0,
                "within_sla": 0,
                "informational": 0,
            })
            if tat["tat_excluded"]:
                bucket["informational"] += 1
                continue
            bucket["total"] += 1
            if t.status == "resolved":
                bucket["resolved"] += 1
            elif t.status == "open":
                bucket["open"] += 1
                if tat["sla_status"] == "overdue":
                    bucket["overdue"] += 1
                elif tat["sla_status"] == "ageing":
                    bucket["ageing"] += 1
                else:
                    bucket["within_sla"] += 1

        return {
            "month": norm_month,
            "timezone": settings.app_timezone,
            "days": [days[k] for k in sorted(days.keys())],
            "server_time": now_utc.isoformat(),
        }

    return app_cache.get_or_compute(cache_key, _compute)


# --------------------------------------------------
# HISTORICAL TICKETS BY DATE (OR WEEK/MONTH RANGE)
# --------------------------------------------------

@app.get("/api/tickets/history")
def list_tickets_history(
    date_str: str = Query(..., alias="date"),
    end_date: str | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: AhudUser = Depends(get_current_ahud_user),
):
    d_start_iso, d_end_iso, start_utc, end_utc = _parse_date_utc_bounds(date_str, end_date)
    cache_key = f"tickets_history:{make_user_scope_key(current_user)}:s={d_start_iso}|e={d_end_iso}"

    def _compute():
        now_utc = datetime.now(timezone.utc)
        stmt = (
            select(Ticket)
            .where(
                Ticket.received_at >= start_utc,
                Ticket.received_at < end_utc,
            )
            .order_by(desc(Ticket.received_at))
        )
        if not current_user.is_admin:
            stmt = stmt.where(Ticket.assignee_id.in_(current_user.assignee_ids))

        rows = db.scalars(stmt).all()
        emp_map = _employee_name_map(db)
        return {
            "date": d_start_iso,
            "end_date": d_end_iso,
            "timezone": settings.app_timezone,
            "count": len(rows),
            "tickets": [ticket_dict(t, db, now=now_utc, emp_map=emp_map, include_email_data=False) for t in rows],
            "server_time": now_utc.isoformat(),
        }

    return app_cache.get_or_compute(cache_key, _compute)


# --------------------------------------------------
# SMART DEFAULT TICKET QUEUE
# --------------------------------------------------

@app.get("/api/tickets/smart")
def smart_tickets(
    fallback_days: int = Query(default=2, ge=1, le=30),
    db: Session = Depends(get_db),
    current_user: AhudUser = Depends(get_current_ahud_user),
):
    cache_key = f"tickets_smart:{make_user_scope_key(current_user)}:fd={fallback_days}"

    def _compute():
        now_utc = datetime.now(timezone.utc)
        scope_filters = [] if current_user.is_admin else [Ticket.assignee_id.in_(current_user.assignee_ids)]

        open_rows = db.scalars(
            select(Ticket)
            .where(
                Ticket.status == "open",
                Ticket.category_key != "information",
                *scope_filters,
            )
            .order_by(desc(Ticket.received_at))
        ).all()

        if open_rows:
            emp_map = _employee_name_map(db)
            return {
                "mode": "unresolved",
                "unresolved_count": len(open_rows),
                "fallback_days": fallback_days,
                "message": f"Showing all {len(open_rows)} unresolved ticket(s) across all dates.",
                "tickets": [ticket_dict(t, db, now=now_utc, emp_map=emp_map, include_email_data=False) for t in open_rows],
                "server_time": now_utc.isoformat(),
            }

        today_local = now_utc.astimezone(APP_TZ).date()
        window_start_local = datetime.combine(
            today_local - timedelta(days=fallback_days - 1),
            dt_time.min,
            tzinfo=APP_TZ,
        )
        window_start_utc = window_start_local.astimezone(timezone.utc)

        resolved_rows = db.scalars(
            select(Ticket)
            .where(
                Ticket.status == "resolved",
                Ticket.category_key != "information",
                Ticket.received_at >= window_start_utc,
                *scope_filters,
            )
            .order_by(desc(Ticket.received_at))
        ).all()

        if resolved_rows:
            emp_map = _employee_name_map(db)
            return {
                "mode": "resolved_fallback",
                "unresolved_count": 0,
                "fallback_days": fallback_days,
                "message": f"All caught up on open tickets. Showing {len(resolved_rows)} resolved ticket(s) from the last {fallback_days} days.",
                "tickets": [ticket_dict(t, db, now=now_utc, emp_map=emp_map, include_email_data=False) for t in resolved_rows],
                "server_time": now_utc.isoformat(),
            }

        return {
            "mode": "empty",
            "unresolved_count": 0,
            "fallback_days": fallback_days,
            "message": "No pending tickets. All caught up!",
            "tickets": [],
            "server_time": now_utc.isoformat(),
        }

    return app_cache.get_or_compute(cache_key, _compute)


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


@app.post("/api/tickets/{ticket_uuid}/summary")
def retry_ticket_summary(
    ticket_uuid: UUID,
    db: Session = Depends(get_db),
    _admin: AhudUser = Depends(require_ahud_admin),
):
    """Admin-only retry or explicit regeneration of a ticket's persisted email summary."""
    ticket = db.get(Ticket, ticket_uuid)
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found")
    if not (ticket.email_data or {}).get("body") and not (ticket.email_data or {}).get("snippet"):
        ticket.summary_status = "missing_content"
        db.commit()
        return ticket_dict(ticket, db)
    if not nim_settings.api_key.strip():
        ticket.summary_status = "not_configured"
        db.commit()
        return ticket_dict(ticket, db)
    queue_summary(ticket_uuid, regenerate=True)
    return ticket_dict(ticket, db)


# --------------------------------------------------
# GMAIL BACKGROUND SYNCHRONIZATION
# --------------------------------------------------

def sync_job_dict(job: GmailSyncJob) -> dict:
    return {
        "job_id": str(job.job_id),
        "status": job.status,
        "requested_by": job.requested_by,
        "progress_message": job.progress_message,
        "total_threads": job.total_threads,
        "processed_threads": job.processed_threads,
        "messages_scanned": getattr(job, "messages_scanned", 0) or 0,
        "created_tickets": job.created_tickets,
        "replies_attached": job.replies_attached,
        "duplicates_skipped": job.duplicates_skipped,
        "auto_resolved": job.auto_resolved,
        "information_reclassified": job.information_reclassified,
        "error_message": job.error_message,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
        "heartbeat_at": job.heartbeat_at.isoformat() if job.heartbeat_at else None,
        "created_at": job.created_at.isoformat() if job.created_at else None,
    }


def _sanitize_sync_error(exc: Exception) -> str:
    msg = str(exc or "").strip()
    lower = msg.lower()
    if any(k in lower for k in ("ratelimit", "quota", "429")):
        return "Gmail API quota or rate limit exceeded. Please wait a minute and retry."
    if any(k in lower for k in ("credentials", "token", "oauth", "invalid_grant", "unauthorized")):
        return "Gmail OAuth authentication failed. Check server credentials/token configuration."
    if any(k in lower for k in ("psycopg", "sqlalchemy", "database", "connection refused", "password")):
        return "A database error occurred while processing Gmail synchronization."
    return msg[:300] or "Gmail synchronization failed unexpectedly."


def recover_stale_sync_jobs(db: Session) -> int:
    """Mark stale queued/running sync jobs as failed so a crashed worker never locks out future syncs."""
    stale_minutes = max(1, int(getattr(settings, "gmail_sync_stale_minutes", 15)))
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(minutes=stale_minutes)

    active_jobs = db.scalars(
        select(GmailSyncJob).where(GmailSyncJob.status.in_(("queued", "running")))
    ).all()

    recovered = 0
    for job in active_jobs:
        last_touch = _ensure_utc(job.heartbeat_at) or _ensure_utc(job.started_at) or _ensure_utc(job.created_at)
        if last_touch and last_touch < cutoff:
            job.status = "failed"
            job.progress_message = "Synchronization timed out (stale job recovered)."
            job.error_message = (
                f"Job remained in active state for over {stale_minutes} minute(s) without heartbeat. "
                "Marked as failed so a new synchronization can run."
            )
            job.completed_at = now_utc
            job.heartbeat_at = now_utc
            recovered += 1

    if recovered:
        db.commit()
        logger.warning("Recovered %d stale Gmail sync job(s).", recovered)
    return recovered


def _update_sync_job(job_id: UUID, **fields) -> None:
    """Commit sync job updates on an independent database session."""
    db = SessionLocal()
    try:
        job = db.get(GmailSyncJob, job_id)
        if not job:
            return
        for key, value in fields.items():
            setattr(job, key, value)
        job.heartbeat_at = datetime.now(timezone.utc)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed updating Gmail sync job %s", job_id)
    finally:
        db.close()


def run_gmail_sync_job(job_id: UUID) -> None:
    """Execute Gmail fetch + ticket ingestion completely outside the HTTP request lifecycle."""
    now_utc = datetime.now(timezone.utc)
    _update_sync_job(
        job_id,
        status="running",
        started_at=now_utc,
        progress_message="Starting Gmail synchronization…",
        error_message="",
    )

    try:
        def _progress(processed, total, message):
            update = {"progress_message": message, "processed_threads": processed}
            if total is not None:
                update["total_threads"] = total
            _update_sync_job(job_id, **update)

        messages = fetch_messages(progress_callback=_progress)

        _update_sync_job(
            job_id,
            messages_scanned=len(messages),
            progress_message=f"Ingesting {len(messages)} message(s) into ticket database…",
        )

        ingest_db = SessionLocal()
        try:
            result = ingest_gmail_messages(ingest_db, messages)
            summary_ids = ingest_db.scalars(
                select(Ticket.ticket_uuid).where(Ticket.summary_status == "pending")
            ).all()
        finally:
            ingest_db.close()

        for ticket_uuid in summary_ids:
            queue_summary(ticket_uuid)

        app_cache.invalidate_all("gmail_sync_completed")

        created = int(result.get("created", 0))
        replies = int(result.get("replies_attached", 0))
        dups = int(result.get("duplicates_skipped", 0))
        auto_res = int(result.get("auto_resolved", 0))
        info_rec = int(result.get("information_reclassified", 0))

        summary_msg = (
            f"Sync completed: {created} new ticket(s), "
            f"{replies} replies attached, {dups} duplicates skipped"
            + (f", {auto_res} auto-resolved." if auto_res else ".")
        )

        _update_sync_job(
            job_id,
            status="completed",
            completed_at=datetime.now(timezone.utc),
            created_tickets=created,
            replies_attached=replies,
            duplicates_skipped=dups,
            auto_resolved=auto_res,
            information_reclassified=info_rec,
            progress_message=summary_msg,
        )
    except Exception as exc:
        logger.exception("Background Gmail sync job %s failed", job_id)
        safe_error = _sanitize_sync_error(exc)
        _update_sync_job(
            job_id,
            status="failed",
            completed_at=datetime.now(timezone.utc),
            progress_message="Gmail synchronization failed.",
            error_message=safe_error,
        )


@app.post(
    "/api/sync/gmail",
    status_code=http_status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_service_key)],
)
def sync_gmail(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: AhudUser = Depends(get_current_ahud_user),
):
    recover_stale_sync_jobs(db)

    existing = db.scalar(
        select(GmailSyncJob)
        .where(GmailSyncJob.status.in_(("queued", "running")))
        .order_by(desc(GmailSyncJob.created_at))
        .limit(1)
    )
    if existing:
        return {
            "job_id": str(existing.job_id),
            "status": existing.status,
            "message": "A Gmail synchronization job is already running.",
            "already_running": True,
            "job": sync_job_dict(existing),
        }

    job = GmailSyncJob(
        status="queued",
        requested_by=(current_user.username or current_user.email or "user")[:120],
        progress_message="Queued for synchronization.",
        heartbeat_at=datetime.now(timezone.utc),
    )
    db.add(job)
    try:
        db.commit()
        db.refresh(job)
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(GmailSyncJob)
            .where(GmailSyncJob.status.in_(("queued", "running")))
            .order_by(desc(GmailSyncJob.created_at))
            .limit(1)
        )
        if existing:
            return {
                "job_id": str(existing.job_id),
                "status": existing.status,
                "message": "A Gmail synchronization job is already running.",
                "already_running": True,
                "job": sync_job_dict(existing),
            }
        raise HTTPException(status_code=409, detail="Could not enqueue Gmail sync job due to concurrent request.")

    worker = threading.Thread(
        target=run_gmail_sync_job,
        args=(job.job_id,),
        name=f"gmail-sync-{str(job.job_id)[:8]}",
        daemon=True,
    )
    worker.start()

    return {
        "job_id": str(job.job_id),
        "status": job.status,
        "message": "Gmail synchronization started.",
        "already_running": False,
        "job": sync_job_dict(job),
    }


@app.get("/api/sync/gmail/status")
def get_latest_gmail_sync_status(
    db: Session = Depends(get_db),
    _current_user: AhudUser = Depends(get_current_ahud_user),
):
    recover_stale_sync_jobs(db)
    job = db.scalar(
        select(GmailSyncJob)
        .order_by(desc(GmailSyncJob.created_at))
        .limit(1)
    )
    if not job:
        return {"status": "idle", "job": None}
    return {
        **sync_job_dict(job),
        "job": sync_job_dict(job),
    }


@app.get("/api/sync/gmail/status/{job_id}")
def get_gmail_sync_status(
    job_id: UUID,
    db: Session = Depends(get_db),
    _current_user: AhudUser = Depends(get_current_ahud_user),
):
    recover_stale_sync_jobs(db)
    job = db.get(GmailSyncJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Sync job not found")
    return sync_job_dict(job)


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
    old_resolved_at = t.resolved_at.isoformat() if t.resolved_at else None
    old_resolved_by = t.resolved_by_email
    action_name = "manual_status_change"
    old_audit = {"status": old}
    new_audit = {"status": payload.status}

    t.status = payload.status
    if payload.status == "resolved":
        t.resolved_by_email = resolver_email
        t.resolved_at = datetime.now(timezone.utc)
        new_audit["resolved_at"] = t.resolved_at.isoformat()
        new_audit["resolved_by_email"] = t.resolved_by_email
    elif payload.status == "open":
        if old == "resolved":
            action_name = "ticket_reopened"
            old_audit["resolved_at"] = old_resolved_at
            old_audit["resolved_by_email"] = old_resolved_by
            # Preserve original received_at & assignee_id; TAT resumes from received_at.
        t.resolved_by_email = None
        t.resolved_at = None

    db.add(
        AuditLog(
            ticket_uuid=t.ticket_uuid,
            actor_id=actor,
            action=action_name,
            old_value=old_audit,
            new_value=new_audit,
            reason=payload.reason or ("Ticket reopened from dashboard" if action_name == "ticket_reopened" else "")
        )
    )

    db.commit()
    app_cache.invalidate_all(action_name)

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

    if is_admin_employee(emp):
        raise HTTPException(
            status_code=400,
            detail="Administrators cannot be assigned tickets."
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
    app_cache.invalidate_all("manual_reassignment")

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

        if is_admin_employee(emp):
            raise HTTPException(
                status_code=400,
                detail="Administrators cannot be assigned tickets."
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
    app_cache.invalidate_all(f"transfer_{tr.status}")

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
    include_admins: bool = Query(default=False),
    db: Session = Depends(get_db),
    _current_user: AhudUser = Depends(get_current_ahud_user),
):
    rows = db.scalars(
        select(Employee).order_by(Employee.display_name)
    ).all()

    result = []
    for e in rows:
        is_adm = is_admin_employee(e)
        if is_adm and not include_admins:
            continue
        result.append({
            "employee_id": e.employee_id,
            "display_name": e.display_name,
            "role": (getattr(e, "role", None) or "user"),
            "is_admin": is_adm,
            "active": e.active,
        })
    return result


# --------------------------------------------------
# ADMIN AUTOMATIC-ASSIGNMENT EXCLUSIONS
# --------------------------------------------------

@app.get("/api/admin/assignment-exclusions")
def list_assignment_exclusions(
    db: Session = Depends(get_db),
    _admin: AhudUser = Depends(require_ahud_admin),
):
    rows = db.scalars(select(AssignmentExclusion).order_by(AssignmentExclusion.employee_id)).all()
    employee_ids = [row.employee_id for row in rows]
    employees_by_id = {
        emp.employee_id: emp
        for emp in db.scalars(select(Employee).where(Employee.employee_id.in_(employee_ids))).all()
    } if employee_ids else {}
    return [
        {
            "employee_id": row.employee_id,
            "display_name": employees_by_id[row.employee_id].display_name if row.employee_id in employees_by_id else row.employee_id,
            "excluded_by": row.excluded_by,
            "excluded_at": row.excluded_at.isoformat() if row.excluded_at else None,
        }
        for row in rows
    ]


@app.get("/api/admin/assignment-exclusions/employees")
def search_exclusion_employees(
    q: str = Query(default="", max_length=180),
    db: Session = Depends(get_db),
    _admin: AhudUser = Depends(require_ahud_admin),
):
    stmt = select(Employee).where(Employee.active == True).order_by(Employee.display_name)  # noqa: E712
    if q.strip():
        term = f"%{q.strip()}%"
        stmt = stmt.where(Employee.display_name.ilike(term) | Employee.employee_id.ilike(term))
    rows = db.scalars(stmt).all()
    return [
        {"employee_id": emp.employee_id, "display_name": emp.display_name, "role": emp.role}
        for emp in rows
        if emp.employee_id not in DEMO_EMPLOYEE_IDS
    ]


@app.post("/api/admin/assignment-exclusions/{employee_id}", status_code=201)
def add_assignment_exclusion(
    employee_id: str,
    db: Session = Depends(get_db),
    current_admin: AhudUser = Depends(require_ahud_admin),
):
    _lock_assignment_exclusions(db)
    emp = db.get(Employee, employee_id)
    if not emp or not emp.active or employee_id in DEMO_EMPLOYEE_IDS:
        db.rollback()
        raise HTTPException(status_code=404, detail="Active AHUD employee not found.")
    existing = db.get(AssignmentExclusion, employee_id)
    if existing:
        db.rollback()
        raise HTTPException(status_code=409, detail="Employee is already excluded from automatic assignment.")
    exclusion = AssignmentExclusion(employee_id=employee_id, excluded_by=current_admin.username)
    db.add(exclusion)
    db.commit()
    app_cache.invalidate_all("assignment_exclusion_added")
    return {"employee_id": employee_id, "display_name": emp.display_name, "message": "Employee excluded from future automatic assignments."}


@app.delete("/api/admin/assignment-exclusions/{employee_id}")
def remove_assignment_exclusion(
    employee_id: str,
    db: Session = Depends(get_db),
    _admin: AhudUser = Depends(require_ahud_admin),
):
    _lock_assignment_exclusions(db)
    exclusion = db.get(AssignmentExclusion, employee_id)
    if not exclusion:
        db.rollback()
        raise HTTPException(status_code=404, detail="Assignment exclusion not found.")
    db.delete(exclusion)
    db.commit()
    app_cache.invalidate_all("assignment_exclusion_removed")
    return {"employee_id": employee_id, "message": "Employee is eligible for future automatic assignments."}
