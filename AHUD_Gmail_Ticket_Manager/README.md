# AHUD Gmail Ticket Manager

Standalone Gmail-to-ticket service designed for integration into AHUD through an application layer.
It does **not** modify AHUD's existing employee/authentication database. It stores email payloads,
ticket state, assignment, transfer requests and audit history in a separate PostgreSQL database.

## Included
- Gmail API inbox sync using `threadId` and message `id`.
- New conversation creates a ticket; additional messages in an existing thread update that ticket.
- Rule-first classification with 11 editable categories. Optional AI fallback is deliberately disabled by default.
- Category-specific round-robin assignment, manual admin reassignment and transfer approval workflow.
- Reply-based auto-resolution only for configured categories and only when a qualifying resolution phrase is found.
- Manual-resolution categories stay open until an employee/admin explicitly resolves them.
- Dashboard inspired by the supplied reference image.
- AHUD integration adapter contract, API guide, SQL schema and deployment instructions.

## Quick start (Windows PowerShell)
1. Install Python 3.11+ and PostgreSQL 14+.
2. Copy `.env.example` to `.env`, then set `DATABASE_URL` and Gmail settings.
3. Create a virtual environment:
   ```powershell
   py -3.11 -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
4. Create a Google Cloud project, enable Gmail API, create OAuth Desktop credentials, and save the downloaded file as `credentials.json` in this folder.
5. Set `GMAIL_USER` in `.env`. The first sync will open a browser for Google consent and create `token.json`.
6. Run:
   ```powershell
   uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
   ```
7. Open http://127.0.0.1:8000

## Important setup notes
- Gmail API OAuth is used. A Gmail API key alone is not sufficient to read a private mailbox. Supply OAuth client credentials and complete consent.
- Never commit `.env`, `credentials.json`, or `token.json`.
- The first sync imports recent inbox messages. Tune `GMAIL_QUERY` and `GMAIL_LOOKBACK_DAYS`.
- Gmail's `threadId` is used for conversation grouping; `id` is used for message-level de-duplication.
- The included dashboard is a standalone reference UI. In production, AHUD should provide the authenticated employee identity and role through a verified JWT or a trusted backend-to-backend integration. Do not trust arbitrary client-supplied identity headers.
- This starter package uses a simple API key for service-to-service protection. Replace/extend it with AHUD's existing auth middleware before production.

## Default categories and resolution policy
The full editable mapping is in `config/categories.json`.
Only `release_enhancement` and `summary_revoke` are configured for reply-based auto-resolution by default.
All other categories require a manual Resolved action. Auto-resolution requires an explicit positive phrase;
a reminder, acknowledgement, question, or ambiguous response does not close a ticket.

## API summary
- `GET /api/dashboard`
- `GET /api/tickets`
- `GET /api/tickets/{ticket_uuid}`
- `POST /api/sync/gmail` (admin/service key)
- `PATCH /api/tickets/{ticket_uuid}/status`
- `POST /api/tickets/{ticket_uuid}/assign`
- `POST /api/tickets/{ticket_uuid}/transfer-requests`
- `GET /api/transfer-requests`
- `POST /api/transfer-requests/{request_id}/decision`
- `GET /api/config/categories`
- `GET /api/health`

See `docs/AHUD_INTEGRATION.md` and `docs/RESOLUTION_AND_ASSIGNMENT.md`.
