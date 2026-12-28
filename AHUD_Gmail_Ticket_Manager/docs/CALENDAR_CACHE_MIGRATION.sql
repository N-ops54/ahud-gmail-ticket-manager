-- Backward-compatible migration for AHUD Gmail Ticket Manager
-- Calendar Integration, Smart Ticket Queue & Admin Assignment Restriction

-- 1. Persist AHUD role on employees so administrators can be strictly excluded
--    from automatic and manual ticket assignments without altering historical tickets.
ALTER TABLE employees
    ADD COLUMN IF NOT EXISTS role VARCHAR(40) DEFAULT 'user';

-- 2. Performance indexes for calendar monthly summaries, historical date lookups,
--    and employee-scoped smart queue queries.
CREATE INDEX IF NOT EXISTS ix_ticket_received_at
    ON email_tickets (received_at);

CREATE INDEX IF NOT EXISTS ix_ticket_assignee_status_received
    ON email_tickets (assignee_id, status, received_at);
