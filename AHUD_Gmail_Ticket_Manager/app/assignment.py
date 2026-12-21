import random
from datetime import datetime, timezone
from sqlalchemy import select
from .models import Employee, AssignmentCursor, AuditLog


DEMO_EMPLOYEE_IDS = {"E001", "E002", "E003"}


def random_assign_ahud(db, ticket, actor_id="system"):
    eligible = db.scalars(
        select(Employee).where(
            Employee.active == True,  # noqa: E712
            Employee.employee_id.notin_(DEMO_EMPLOYEE_IDS),
        )
    ).all()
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
    eligible = db.scalars(select(Employee).where(Employee.active == True).order_by(Employee.employee_id)).all()
    eligible = [e for e in eligible if not e.eligible_categories or ticket.category_key in e.eligible_categories]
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
    db.add(AuditLog(ticket_uuid=ticket.ticket_uuid, actor_id=actor_id, action="round_robin_assigned",
                    old_value={"assignee_id": old}, new_value={"assignee_id": chosen.employee_id},
                    reason=f"Category round robin: {ticket.category_key}"))
    return chosen
