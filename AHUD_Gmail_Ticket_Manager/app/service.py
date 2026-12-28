
from datetime import datetime, timezone

from sqlalchemy import create_engine, select, func, text

from .models import Ticket, ProcessedMessage, AuditLog, Employee
from .classifier import classify, resolution_match
from .assignment import round_robin_assign, random_assign_ahud, is_admin_employee, ADMIN_ROLES
from .cache import app_cache
from .settings import settings


def parse_dt(value):
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def auto_resolve_ticket(db, ticket, reason):
    if ticket.status != "open":
        return False

    ticket.status = "resolved"
    ticket.auto_resolution_reason = reason

    db.add(AuditLog(
        ticket_uuid=ticket.ticket_uuid,
        actor_id="gmail-reply-rule",
        action="auto_resolved",
        old_value={"status": "open"},
        new_value={"status": "resolved"},
        reason=reason
    ))
    return True


def mark_informational(ticket, category):
    ticket.category_key = "information"
    ticket.category_name = category["name"]
    ticket.resolution_mode = "none"
    ticket.status = "informational"


def sync_employees_from_ahud_prod(db):
    """
    Sync active non-admin L1 users directly from hpl_prod's auth.users table
    so Ticket Manager never assigns tickets to hpl_dev or admin/L2 users.
    """
    prod_url = (settings.ahud_prod_database_url or "").strip()
    if not prod_url:
        return 0
    excluded_roles = ADMIN_ROLES | {"l2"}
    try:
        prod_engine = create_engine(prod_url, pool_pre_ping=True)
        with prod_engine.connect() as conn:
            rows = conn.execute(
                text("SELECT username, email, role, is_active FROM auth.users WHERE username IS NOT NULL")
            ).fetchall()
        prod_engine.dispose()
    except Exception:
        return 0

    active_ids = set()
    synced = 0
    for r in rows:
        uname = (r[0] or r[1] or "").strip()
        if not uname:
            continue
        role_lower = (r[2] or "user").strip().lower()
        is_active = r[3]
        emp_id = uname[:80]
        display = uname[:180]
        is_assignable = (is_active is not False) and (role_lower not in excluded_roles)
        if is_assignable:
            active_ids.add(emp_id)
        emp = db.get(Employee, emp_id)
        if emp is None:
            db.add(
                Employee(
                    employee_id=emp_id,
                    display_name=display,
                    role=role_lower[:40],
                    active=is_assignable,
                    eligible_categories=[],
                )
            )
        else:
            emp.display_name = display
            emp.role = role_lower[:40]
            emp.active = is_assignable
        if is_assignable:
            synced += 1

    if synced > 0:
        # Deactivate any employee not in active hpl_prod L1 users (e.g. demo or hpl_dev or admin/L2)
        all_emps = db.scalars(select(Employee)).all()
        for emp in all_emps:
            if emp.employee_id not in active_ids:
                emp.active = False
        db.commit()
        app_cache.invalidate_all("employees_synced")

    return synced


def reassign_stale_tickets_to_ahud_prod(db):
    """
    Reassign only non-informational tickets whose assignee_id is missing or
    points to a demo placeholder (E001-E003). Historical tickets assigned to
    administrators are strictly preserved and never silently reassigned.
    """
    sync_employees_from_ahud_prod(db)
    all_emps = db.scalars(select(Employee)).all()
    emp_by_id = {e.employee_id: e for e in all_emps}
    active_ids = {
        e.employee_id
        for e in all_emps
        if e.active and not is_admin_employee(e) and e.employee_id not in {"E001", "E002", "E003"}
    }
    if not active_ids:
        return 0

    tickets = db.scalars(select(Ticket).where(Ticket.status != "informational")).all()
    reassigned = 0
    for ticket in tickets:
        # Never automatically reassign historical tickets currently assigned to an admin.
        if ticket.assignee_id and is_admin_employee(emp_by_id.get(ticket.assignee_id)):
            continue
        if not ticket.assignee_id or ticket.assignee_id not in active_ids:
            if random_assign_ahud(db, ticket, actor_id="system-cleanup"):
                reassigned += 1

    if reassigned > 0:
        db.commit()
        app_cache.invalidate_all("stale_tickets_reassigned")
    return reassigned


def ingest_gmail_messages(db, messages):
    reassign_stale_tickets_to_ahud_prod(db)
    created = 0
    replies = 0
    duplicates = 0
    auto_resolved = 0
    information_reclassified = 0

    for msg in sorted(messages, key=lambda x: x.get("date", "")):
        mid = msg["id"]
        tid = msg["threadId"]

        existing_message = db.scalar(select(ProcessedMessage).where(
            ProcessedMessage.provider == "gmail",
            ProcessedMessage.provider_message_id == mid
        ))

        if existing_message:
            duplicates += 1
            continue

        subject = msg.get("subject", "")
        body = msg.get("body") or msg.get("snippet", "")
        sender = msg.get("from", "")

        cat = classify(subject, body, sender)

        ticket = db.scalar(select(Ticket).where(
            Ticket.provider == "gmail",
            Ticket.provider_thread_id == tid
        ))

        if ticket is None:
            ticket = Ticket(
                provider="gmail",
                provider_thread_id=tid,
                provider_message_id=mid,
                email_data=msg,
                subject=subject,
                sender=sender,
                received_at=parse_dt(msg.get("date", "")),
                last_message_at=parse_dt(msg.get("date", "")),
                category_key=cat["key"],
                category_name=cat["name"],
                resolution_mode=cat.get("resolution_mode", "manual")
            )

            db.add(ticket)
            db.flush()

            if cat["key"] == "information":
                mark_informational(ticket, cat)
            else:
                random_assign_ahud(db, ticket)

            created += 1

        else:
            replies += 1

            ticket.last_message_at = parse_dt(msg.get("date", ""))
            ticket.last_reply_excerpt = body[:3000]

            email_data = ticket.email_data or {}
            history = email_data.get("message_history", [])

            history.append({
                key: msg.get(key)
                for key in (
                    "id", "threadId", "from", "to",
                    "date", "snippet", "body"
                )
            })

            ticket.email_data = {
                **email_data,
                "message_history": history[-50:]
            }

            # A Summary / Revoke reply resolves its ticket.
            if ticket.category_key == "summary_revoke":
                if auto_resolve_ticket(
                    db,
                    ticket,
                    "Reply received in Summary / Revoke thread."
                ):
                    auto_resolved += 1

            elif ticket.resolution_mode == "reply_auto":
                matched, reason = resolution_match(
                    ticket.category_key, body
                )

                if matched and auto_resolve_ticket(db, ticket, reason):
                    auto_resolved += 1

        db.add(ProcessedMessage(
            provider="gmail",
            provider_message_id=mid,
            provider_thread_id=tid,
            ticket_uuid=ticket.ticket_uuid
        ))

    db.flush()

    # Reclassify existing tickets using their original sender and subject.
    existing_tickets = db.scalars(
        select(Ticket).where(Ticket.provider == "gmail")
    ).all()

    for ticket in existing_tickets:
        cat = classify(ticket.subject or "", "", ticket.sender or "")

        if cat["key"] == "information":
            if ticket.category_key != "information" or ticket.status != "informational":
                mark_informational(ticket, cat)
                information_reclassified += 1

    # Backfill Summary / Revoke replies already recorded in PostgreSQL.
    reply_counts = db.execute(
        select(
            ProcessedMessage.ticket_uuid,
            func.count(ProcessedMessage.id)
        )
        .join(
            Ticket,
            Ticket.ticket_uuid == ProcessedMessage.ticket_uuid
        )
        .where(
            ProcessedMessage.provider == "gmail",
            ProcessedMessage.provider_message_id != Ticket.provider_message_id,
            Ticket.category_key == "summary_revoke",
            Ticket.status == "open"
        )
        .group_by(ProcessedMessage.ticket_uuid)
    ).all()

    for ticket_uuid, count in reply_counts:
        ticket = db.get(Ticket, ticket_uuid)

        if ticket and count and auto_resolve_ticket(
            db,
            ticket,
            f"Backfilled from {count} previously processed reply message(s)."
        ):
            auto_resolved += 1

    db.commit()

    if created or replies or auto_resolved or information_reclassified:
        app_cache.invalidate_all("gmail_sync")

    return {
        "created": created,
        "replies_attached": replies,
        "duplicates_skipped": duplicates,
        "auto_resolved": auto_resolved,
        "information_reclassified": information_reclassified
    }


def seed_employees(db, roster):
    if db.scalar(select(Employee.employee_id).limit(1)):
        return

    for item in roster.split(","):
        if ":" in item:
            emp_id, name = item.split(":", 1)

            db.add(Employee(
                employee_id=emp_id.strip(),
                display_name=name.strip(),
                active=True,
                eligible_categories=[]
            ))

    db.commit()
