-- Backward-compatible migration for Background Gmail Synchronization
-- AHUD Gmail Ticket Manager

CREATE TABLE IF NOT EXISTS gmail_sync_jobs (
    job_id UUID PRIMARY KEY,
    status VARCHAR(20) NOT NULL DEFAULT 'queued',
    requested_by VARCHAR(120) NOT NULL DEFAULT '',
    progress_message TEXT NOT NULL DEFAULT 'Queued for synchronization.',
    total_threads INTEGER NULL,
    processed_threads INTEGER NOT NULL DEFAULT 0,
    messages_scanned INTEGER NOT NULL DEFAULT 0,
    created_tickets INTEGER NOT NULL DEFAULT 0,
    replies_attached INTEGER NOT NULL DEFAULT 0,
    duplicates_skipped INTEGER NOT NULL DEFAULT 0,
    auto_resolved INTEGER NOT NULL DEFAULT 0,
    information_reclassified INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT '',
    started_at TIMESTAMPTZ NULL,
    completed_at TIMESTAMPTZ NULL,
    heartbeat_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_gmail_sync_jobs_status
    ON gmail_sync_jobs (status);

CREATE INDEX IF NOT EXISTS ix_gmail_sync_jobs_created_at
    ON gmail_sync_jobs (created_at DESC);

-- Atomic database-level lock: guarantees at most ONE queued or running Gmail sync
-- job across all workers and processes at any time.
CREATE UNIQUE INDEX IF NOT EXISTS uq_gmail_sync_jobs_active
    ON gmail_sync_jobs ((1))
    WHERE status IN ('queued', 'running');
