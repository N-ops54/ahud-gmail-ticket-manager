-- Backward-compatible Performance Index Migration for AHUD Gmail Ticket Manager
-- Target tables match actual PostgreSQL schema: email_tickets, employees,
-- processed_messages, transfer_requests, gmail_sync_jobs.

-- 1. Partial index for Smart Queue unresolved actionable tickets
--    Query: WHERE status = 'open' AND category_key <> 'information' ORDER BY received_at ASC
CREATE INDEX IF NOT EXISTS ix_ticket_open_received
    ON email_tickets (received_at ASC)
    WHERE status = 'open' AND category_key <> 'information';

-- 2. Composite index for category + status filtering
CREATE INDEX IF NOT EXISTS ix_ticket_category_status
    ON email_tickets (category_key, status);

-- 3. Last message timestamp (descending) for reply activity ordering
CREATE INDEX IF NOT EXISTS ix_ticket_last_message_at
    ON email_tickets (last_message_at DESC);

-- 4. Partial index for resolved timestamps (for SLA/audit reporting)
CREATE INDEX IF NOT EXISTS ix_ticket_resolved_at
    ON email_tickets (resolved_at DESC)
    WHERE resolved_at IS NOT NULL;

-- 5. Employee-scoped Calendar summary & history range queries
CREATE INDEX IF NOT EXISTS ix_ticket_assignee_received
    ON email_tickets (assignee_id, received_at DESC);

-- 6. Active employee lookup
CREATE INDEX IF NOT EXISTS ix_employees_active
    ON employees (active, display_name);

-- 7. Transfer request lookups (per ticket and admin pending queue)
CREATE INDEX IF NOT EXISTS ix_transfer_ticket_uuid
    ON transfer_requests (ticket_uuid);

CREATE INDEX IF NOT EXISTS ix_transfer_status_created
    ON transfer_requests (status, created_at DESC);

-- Note: processed_messages already has unique constraint uq_processed_provider_message
-- on (provider, provider_message_id) with 0 duplicates verified.

-- Update planner statistics
ANALYZE email_tickets;
ANALYZE employees;
ANALYZE processed_messages;
ANALYZE transfer_requests;

-- Rollback instructions:
-- DROP INDEX IF EXISTS ix_ticket_open_received;
-- DROP INDEX IF EXISTS ix_ticket_category_status;
-- DROP INDEX IF EXISTS ix_ticket_last_message_at;
-- DROP INDEX IF EXISTS ix_ticket_resolved_at;
-- DROP INDEX IF EXISTS ix_ticket_assignee_received;
-- DROP INDEX IF EXISTS ix_employees_active;
-- DROP INDEX IF EXISTS ix_transfer_ticket_uuid;
-- DROP INDEX IF EXISTS ix_transfer_status_created;
