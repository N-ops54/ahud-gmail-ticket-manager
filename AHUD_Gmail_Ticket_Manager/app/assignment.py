import random
from datetime import datetime, timezone
from sqlalchemy import select, text
from .models import Employee, AssignmentCursor, AssignmentExclusion, AuditLog


DEMO_EMPLOYEE_IDS = {"E001", "E002", "E003"}
ADMIN_ROLES = {"admin", "l1_admin", "l2_admin"}


def is_admin_employee(emp: Employee | None) -> bool:
    """Return True if an employee record represents an administrator role."""
    if emp is None:
        return False
    role_val = (getattr(emp, "role", None) or "").strip().lower()
    return role_val in ADMIN_ROLES


def _lock_assignment_exclusions(db):
    # Shared transaction lock also used by exclusion writes. This closes the
    # race between reading eligibility and an administrator adding an exclusion.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('ticket-manager-assignment-exclusions'))"))


def _non_admin_active_employees(db, category_key: str | None = None) -> list[Employee]:
    excluded_ids = set(db.scalars(select(AssignmentExclusion.employee_id)).all())
    eligible = db.scalars(
        select(Employee).where(
            Employee.active == True,  # noqa: E712
            Employee.employee_id.notin_(DEMO_EMPLOYEE_IDS),
        ).order_by(Employee.employee_id)
    ).all()
    result = [e for e in eligible if not is_admin_employee(e) and e.employee_id not in excluded_ids]
    if category_key:
        result = [e for e in result if not e.eligible_categories or category_key in e.eligible_categories]
    return result


def random_assign_ahud(db, ticket, actor_id="system"):
    _lock_assignment_exclusions(db)
    eligible = _non_admin_active_employees(db)
    if not eligible:
        return None
    chosen = random.choice(eligible)
    old = ticket.assignee_id
    ticket.assignee_id = chosen.employee_id
    ticket.assigned_at = datetime.now(timezone.utc)
    db.add(
        AuditLog(
            ticket_uuid=ticket.ticket_uuid,
            actor_id=actor_id,
            action="random_ahud_assigned",
            old_value={"assignee_id": old},
            new_value={"assignee_id": chosen.employee_id},
            reason=f"Random AHUD user assignment: {chosen.display_name}",
        )
    )
    return chosen


def round_robin_assign(db, ticket, actor_id="system"):
    _lock_assignment_exclusions(db)
    eligible = _non_admin_active_employees(db, category_key=ticket.category_key)
    if not eligible:
        return None
    cursor = db.get(AssignmentCursor, ticket.category_key)
    last_id = cursor.last_employee_id if cursor else None
    ids = [e.employee_id for e in eligible]
    next_index = (ids.index(last_id) + 1) % len(ids) if last_id in ids else 0
    chosen = eligible[next_index]
    if cursor is None:
        cursor = AssignmentCursor(category_key=ticket.category_key, last_employee_id=chosen.employee_id)
        db.add(cursor)
    else:
        cursor.last_employee_id = chosen.employee_id
    old = ticket.assignee_id
    ticket.assignee_id = chosen.employee_id
    ticket.assigned_at = datetime.now(timezone.utc)
    db.add(
        AuditLog(
            ticket_uuid=ticket.ticket_uuid,
            actor_id=actor_id,
            action="round_robin_assigned",
            old_value={"assignee_id": old},
            new_value={"assignee_id": chosen.employee_id},
            reason=f"Category round robin: {ticket.category_key}",
        )
    )
    return chosen
