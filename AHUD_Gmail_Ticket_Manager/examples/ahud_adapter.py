"""Illustrative AHUD backend adapter. Replace auth/user extraction for the real AHUD stack."""
import os
import httpx

TICKET_SERVICE_URL = os.getenv("TICKET_SERVICE_URL", "http://ticket-manager.internal:8000")
TICKET_SERVICE_KEY = os.getenv("TICKET_SERVICE_KEY", "")

async def _request(method, path, current_user, *, json=None, params=None):
    # current_user must come from AHUD's verified auth dependency, never from request body.
    headers = {
        "X-Service-Key": TICKET_SERVICE_KEY,
        "X-AHUD-Employee-ID": str(current_user.employee_id),
        "X-AHUD-Role": str(current_user.role),
    }
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.request(method, TICKET_SERVICE_URL + path,
                                        headers=headers, json=json, params=params)
        response.raise_for_status()
        return response.json()

async def list_tickets(current_user, filters):
    return await _request("GET", "/api/tickets", current_user, params=filters)

async def resolve_ticket(current_user, ticket_uuid, reason="Resolved in AHUD"):
    return await _request("PATCH", f"/api/tickets/{ticket_uuid}/status", current_user,
                          json={"status":"resolved","actor_id":str(current_user.employee_id),"reason":reason})

async def request_transfer(current_user, ticket_uuid, reason, target_employee_id=None):
    return await _request("POST", f"/api/tickets/{ticket_uuid}/transfer-requests", current_user,
                          json={"requester_id":str(current_user.employee_id),
                                "requested_employee_id":target_employee_id,"reason":reason})

async def admin_assign(current_user, ticket_uuid, employee_id, reason):
    if str(current_user.role).lower() not in {"admin", "superadmin"}:
        raise PermissionError("Admin role required")
    return await _request("POST", f"/api/tickets/{ticket_uuid}/assign", current_user,
                          json={"employee_id":employee_id,"actor_id":str(current_user.employee_id),"reason":reason})
