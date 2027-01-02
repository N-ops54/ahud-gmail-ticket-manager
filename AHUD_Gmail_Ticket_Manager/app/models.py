import uuid
from datetime import datetime, timezone
from sqlalchemy import String, DateTime, Boolean, Integer, Text, ForeignKey, UniqueConstraint, Index
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from .database import Base

def utcnow():
    return datetime.now(timezone.utc)

class Employee(Base):
    __tablename__ = "employees"
    employee_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(180))
    role: Mapped[str] = mapped_column(String(40), default="user")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    eligible_categories: Mapped[list] = mapped_column(JSONB, default=list)

class Ticket(Base):
    __tablename__ = "email_tickets"
    __table_args__ = (
        UniqueConstraint("provider", "provider_thread_id", name="uq_provider_thread"),
        Index("ix_ticket_status_received", "status", "received_at"),
        Index("ix_ticket_received_at", "received_at"),
        Index("ix_ticket_assignee_status_received", "assignee_id", "status", "received_at"),
    )
    ticket_uuid: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(20), default="gmail")
    provider_thread_id: Mapped[str] = mapped_column(String(255), index=True)
    provider_message_id: Mapped[str] = mapped_column(String(255), index=True)
    email_data: Mapped[dict] = mapped_column(JSONB)
    email_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_status: Mapped[str] = mapped_column(String(30), default="pending")
    summary_generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    summary_model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    summary_source_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    subject: Mapped[str] = mapped_column(String(1000), default="")
    sender: Mapped[str] = mapped_column(String(500), default="")
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    category_key: Mapped[str] = mapped_column(String(80), default="other", index=True)
    category_name: Mapped[str] = mapped_column(String(180), default="Other / Unclassified")
    status: Mapped[str] = mapped_column(String(20), default="open", index=True)
    resolution_mode: Mapped[str] = mapped_column(String(20), default="manual")
    assignee_id: Mapped[str | None] = mapped_column(ForeignKey("employees.employee_id"), nullable=True)
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_message_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_reply_excerpt: Mapped[str] = mapped_column(Text, default="")
    auto_resolution_reason: Mapped[str] = mapped_column(Text, default="")
    resolved_by_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

class ProcessedMessage(Base):
    __tablename__ = "processed_messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(20))
    provider_message_id: Mapped[str] = mapped_column(String(255))
    provider_thread_id: Mapped[str] = mapped_column(String(255))
    ticket_uuid: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("email_tickets.ticket_uuid"))
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (UniqueConstraint("provider", "provider_message_id", name="uq_processed_provider_message"),)

class AssignmentCursor(Base):
    __tablename__ = "assignment_cursors"
    category_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    last_employee_id: Mapped[str | None] = mapped_column(String(80), nullable=True)


class AssignmentExclusion(Base):
    """AHUD employee ID excluded from automatic assignment (no employee master data)."""
    __tablename__ = "assignment_exclusions"
    employee_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    excluded_by: Mapped[str] = mapped_column(String(80))
    excluded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class TransferRequest(Base):
    __tablename__ = "transfer_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_uuid: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("email_tickets.ticket_uuid"))
    requester_id: Mapped[str] = mapped_column(String(80))
    requested_employee_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    decided_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    decision_note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

class AuditLog(Base):
    __tablename__ = "ticket_audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_uuid: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    actor_id: Mapped[str] = mapped_column(String(80))
    action: Mapped[str] = mapped_column(String(80))
    old_value: Mapped[dict] = mapped_column(JSONB, default=dict)
    new_value: Mapped[dict] = mapped_column(JSONB, default=dict)
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class GmailSyncJob(Base):
    __tablename__ = "gmail_sync_jobs"
    job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    requested_by: Mapped[str] = mapped_column(String(120), default="")
    progress_message: Mapped[str] = mapped_column(Text, default="Queued for synchronization.")
    total_threads: Mapped[int | None] = mapped_column(Integer, nullable=True)
    processed_threads: Mapped[int] = mapped_column(Integer, default=0)
    messages_scanned: Mapped[int] = mapped_column(Integer, default=0)
    created_tickets: Mapped[int] = mapped_column(Integer, default=0)
    replies_attached: Mapped[int] = mapped_column(Integer, default=0)
    duplicates_skipped: Mapped[int] = mapped_column(Integer, default=0)
    auto_resolved: Mapped[int] = mapped_column(Integer, default=0)
    information_reclassified: Mapped[int] = mapped_column(Integer, default=0)
    error_message: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
