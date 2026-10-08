from datetime import datetime, timezone
from enum import Enum
from typing import Optional, Dict, Any
from pydantic import BaseModel, Field

class RecoveryResult(str, Enum):
    SUCCESS = "SUCCESS"
    PARTIAL = "PARTIAL"
    IN_PROGRESS = "IN_PROGRESS"
    TIMED_OUT = "TIMED_OUT"
    FAILURE = "FAILURE"

class RecoveryAttempt(BaseModel):
    incident_id: str
    attempt_number: int
    action: str
    recovery_level: int = 1
    started_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    completed_at: Optional[datetime] = None
    result: RecoveryResult = RecoveryResult.IN_PROGRESS
    diagnostic_output: Optional[Dict[str, Any]] = None
    error: Optional[str] = None