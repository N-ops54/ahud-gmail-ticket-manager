from pydantic import BaseModel, Field
from typing import Optional

class StatusUpdate(BaseModel):
    status: str
    actor_id: str
    reason: str = ""
    resolved_by_email: Optional[str] = None

class AssignRequest(BaseModel):
    employee_id: str
    actor_id: str
    reason: str = "Admin assignment"

class TransferCreate(BaseModel):
    requester_id: str
    requested_employee_id: Optional[str] = None
    reason: str = Field(min_length=3)

class TransferDecision(BaseModel):
    admin_id: str
    decision: str
    note: str = ""
