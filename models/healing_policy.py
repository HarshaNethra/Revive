from pydantic import BaseModel, Field
from datetime import datetime, timezone
from typing import Optional, Dict, Any
from enum import Enum
from models.resource import ServiceType

class Severity(str, Enum):
    LOW="LOW"
    MEDIUM="MEDIUM"
    HIGH="HIGH"
    CRITICAL="CRITICAL"

class HealingPolicy(BaseModel):
    policy_id: str
    service_type: ServiceType
    failure_type: str
    severity: Severity
    diagnosis_action: str
    remediation_action: str
    verification_action: str
    max_attempts: int=3
    cooldown_seconds: int=300
    enabled: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))