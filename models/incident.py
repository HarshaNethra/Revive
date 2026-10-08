from datetime import datetime, timezone
from enum import Enum
from typing import Optional, Dict, Any
from pydantic import BaseModel, Field
from models.resource import ServiceType
from models.healing_policy import Severity

class IncidentStatus(str, Enum):
    DETECTED = "DETECTED"
    DIAGNOSING = "DIAGNOSING"
    REMEDIATING = "REMEDIATING"
    VERIFYING = "VERIFYING"
    RECOVERED = "RECOVERED"
    ESCALATED = "ESCALATED"
    FAILED = "FAILED"

class Incident(BaseModel):
    incident_id: str
    resource_id: str
    service_type: ServiceType
    failure_type: str
    severity: Severity = Severity.MEDIUM
    status: IncidentStatus = IncidentStatus.DETECTED
    detection_source: str
    detected_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    diagnosis: Optional[Dict[str, Any]] = None
    selected_policy: Optional[str] = None
    current_recovery_level: int = 1
    resolved_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))