# AHUD application-layer integration

## Recommended integration boundary

Keep the email-ticket database separate from AHUD's current PostgreSQL database. This service owns:
- Gmail message/thread identifiers and raw email JSONB
- ticket category, status and reply-resolution outcome
- assignment cursor, transfer requests and ticket audit log

AHUD remains the source of truth for:
- employee identity and display name
- login/session and role permissions
- admin/employee authorization

The application layer joins these domains using `ticket_uuid` and the AHUD employee ID. There is no cross-database foreign key. The service stores the AHUD employee ID as a stable identifier in assignment fields.

## Integration sequence
1. AHUD user signs in using existing authentication.
2. AHUD backend validates the session/JWT and obtains employee ID + role from its own database.
3. AHUD frontend calls the ticket service through the AHUD backend (recommended) or a secured internal API gateway.
4. AHUD backend forwards the verified identity/role context. The ticket service must verify a signed JWT or service-to-service token; do not trust user-controlled headers.
5. Admin-only endpoints are protected by AHUD role checks before forwarding.
6. Employee actions are limited to viewing assigned tickets, requesting transfer and manually resolving/reopening tickets, subject to AHUD policy.

## Suggested AHUD adapter contract

Create a small module in AHUD backend, for example `email_ticket_adapter.py`, with functions:
- `list_tickets(current_user, filters)`
- `get_ticket(current_user, ticket_uuid)`
- `resolve_ticket(current_user, ticket_uuid, reason)`
- `request_transfer(current_user, ticket_uuid, target_employee_id, reason)`
- `admin_assign(current_admin, ticket_uuid, employee_id, reason)`
- `admin_decide_transfer(current_admin, request_id, decision, note)`

The AHUD developer should implement these functions using the existing auth dependency and HTTP client. The included `examples/ahud_adapter.py` is a starting point, not a drop-in integration because AHUD's exact framework, auth middleware and route structure have not been supplied.

## API routes
- `GET /api/dashboard`
- `GET /api/tickets?status=open&category=issue&assignee=E001&q=keyword`
- `GET /api/tickets/{ticket_uuid}`
- `POST /api/sync/gmail` (service/admin only)
- `PATCH /api/tickets/{ticket_uuid}/status`
- `POST /api/tickets/{ticket_uuid}/assign` (admin only)
- `POST /api/tickets/{ticket_uuid}/transfer-requests`
- `GET /api/transfer-requests` (admin only)
- `POST /api/transfer-requests/{request_id}/decision` (admin only)
- `GET /api/employees`

## Identity and authorization
For local development, the sample UI asks for an actor ID when resolving. Remove that prompt during AHUD integration and pass the identity from AHUD's authenticated server-side context. Do not expose the service API key to browser JavaScript. In production, put the ticket service behind a private network/API gateway and verify signed tokens on every request.

## Employee synchronization
Replace `DEV_EMPLOYEES` seeding with a scheduled AHUD-to-ticket-service employee sync or a backend call to AHUD's employee directory. Keep AHUD employee IDs unchanged. Populate category eligibility in the ticket service based on the approved assignment roster.

## Gmail sync scheduling
The included button triggers a manual sync. For production, call `POST /api/sync/gmail` from a scheduler (e.g. every 2–5 minutes) using a server-side service key. Gmail push notifications via Pub/Sub can be added later. Make sync idempotent using `(provider, provider_message_id)` and thread grouping using `(provider, provider_thread_id)`.

## What the AHUD developer needs from you
- AHUD repository/backend framework and current auth dependency
- AHUD employee ID field and role names (admin/employee)
- employee/category assignment roster
- approved API hosting URL/network route
- Gmail OAuth client JSON and mailbox consent
- PostgreSQL connection string for this new ticket database
