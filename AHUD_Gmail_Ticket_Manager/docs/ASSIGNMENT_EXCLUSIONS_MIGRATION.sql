-- Ticket Manager Dashboard PostgreSQL database only.
-- Stores AHUD employee IDs as references; no employee master data is copied here.
CREATE TABLE IF NOT EXISTS assignment_exclusions (
    employee_id VARCHAR(80) PRIMARY KEY,
    excluded_by VARCHAR(80) NOT NULL,
    excluded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
