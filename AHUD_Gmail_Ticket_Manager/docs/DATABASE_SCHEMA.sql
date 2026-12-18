-- Tables are created automatically by SQLAlchemy on first run.
-- This SQL is supplied for review/DBA planning; run only if you prefer managed migrations.
CREATE TABLE employees (
  employee_id VARCHAR(80) PRIMARY KEY,
  display_name VARCHAR(180) NOT NULL,
  active BOOLEAN NOT NULL DEFAULT TRUE,
  eligible_categories JSONB NOT NULL DEFAULT '[]'::jsonb
);
CREATE TABLE email_tickets (
  ticket_uuid UUID PRIMARY KEY,
  provider VARCHAR(20) NOT NULL,
  provider_thread_id VARCHAR(255) NOT NULL,
  provider_message_id VARCHAR(255) NOT NULL,
  email_data JSONB NOT NULL,
  subject VARCHAR(1000),
  sender VARCHAR(500),
  received_at TIMESTAMPTZ NOT NULL,
  category_key VARCHAR(80) NOT NULL,
  category_name VARCHAR(180) NOT NULL,
  status VARCHAR(20) NOT NULL DEFAULT 'open',
  resolution_mode VARCHAR(20) NOT NULL DEFAULT 'manual',
  assignee_id VARCHAR(80) REFERENCES employees(employee_id),
  assigned_at TIMESTAMPTZ,
  last_message_at TIMESTAMPTZ,
  last_reply_excerpt TEXT,
  auto_resolution_reason TEXT,
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  UNIQUE(provider, provider_thread_id)
);
CREATE TABLE processed_messages (
  id BIGSERIAL PRIMARY KEY,
  provider VARCHAR(20) NOT NULL,
  provider_message_id VARCHAR(255) NOT NULL,
  provider_thread_id VARCHAR(255) NOT NULL,
  ticket_uuid UUID NOT NULL REFERENCES email_tickets(ticket_uuid),
  processed_at TIMESTAMPTZ NOT NULL,
  UNIQUE(provider, provider_message_id)
);
