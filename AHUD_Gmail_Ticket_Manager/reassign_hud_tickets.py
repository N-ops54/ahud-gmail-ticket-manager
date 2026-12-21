"""Reset demo & previous HUD assignees, sync eligible non-admin HUD users, and randomly reassign tickets."""

from __future__ import annotations

from pathlib import Path
import sys

from dotenv import dotenv_values
from sqlalchemy import create_engine, delete, func, select, text, update

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.assignment import DEMO_EMPLOYEE_IDS, random_assign_ahud
from app.database import SessionLocal
from app.models import Employee, Ticket

EXCLUDED_ROLES = {"admin", "l1_admin", "l2_admin"}
TASK_MANAGER_ENV = Path("/home/node/ai_projects/TASK-MANAGER-HIS/backend/.env")


def load_hud_users() -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    env_vals = dotenv_values(TASK_MANAGER_ENV)
    raw_url = str(env_vals.get("POSTGRES_URL") or "").strip()
    if not raw_url:
        raise RuntimeError(f"POSTGRES_URL not found in {TASK_MANAGER_ENV}")

    sync_url = raw_url.replace("postgresql+asyncpg://", "postgresql+psycopg://", 1)
    hud_engine = create_engine(sync_url)
    with hud_engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT username, role
                FROM auth.users
                WHERE is_active = TRUE
                  AND username IS NOT NULL
                  AND BTRIM(username) <> ''
                ORDER BY username
                """
            )
        ).fetchall()

    eligible: list[tuple[str, str]] = []
    excluded: list[tuple[str, str]] = []
    for username, role in rows:
        uname = str(username).strip()
        role_norm = str(role or "").strip().lower()
        if role_norm in EXCLUDED_ROLES:
            excluded.append((uname, role_norm))
        else:
            eligible.append((uname, role_norm))
    return eligible, excluded


def main() -> None:
    eligible_users, excluded_users = load_hud_users()
    if not eligible_users:
        raise RuntimeError("No eligible non-admin HUD users found; aborting reassignment.")

    print(f"Eligible HUD users ({len(eligible_users)}): {[u for u, _ in eligible_users]}")
    print(f"Excluded admin users ({len(excluded_users)}): {excluded_users}")

    with SessionLocal() as db:
        before = db.execute(
            select(Ticket.assignee_id, Ticket.status, func.count())
            .group_by(Ticket.assignee_id, Ticket.status)
            .order_by(Ticket.assignee_id)
        ).all()
        print("Before assignments:", before)

        # 1. Remove all current assignees (demo + previous HUD assignees) from tickets
        db.execute(update(Ticket).values(assignee_id=None, assigned_at=None))
        db.flush()

        # 2. Remove demo and stale/admin employees, keep only eligible non-admin HUD users
        eligible_ids = {uname[:80] for uname, _ in eligible_users}
        db.execute(delete(Employee).where(Employee.employee_id.notin_(eligible_ids)))
        db.execute(delete(Employee).where(Employee.employee_id.in_(DEMO_EMPLOYEE_IDS)))
        db.flush()

        for uname, _role in eligible_users:
            emp_id = uname[:80]
            display = uname[:180]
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
        db.flush()

        # 3. Randomly assign all non-informational tickets across eligible HUD employees
        tickets = db.scalars(
            select(Ticket).where(Ticket.status != "informational")
        ).all()
        reassigned = 0
        for ticket in tickets:
            if random_assign_ahud(db, ticket, actor_id="hud-rebalance") is not None:
                reassigned += 1

        db.commit()

        after = db.execute(
            select(Ticket.assignee_id, Ticket.status, func.count())
            .group_by(Ticket.assignee_id, Ticket.status)
            .order_by(Ticket.assignee_id)
        ).all()
        print(f"Reassigned {reassigned} non-informational ticket(s).")
        print("After assignments:", after)


if __name__ == "__main__":
    main()
