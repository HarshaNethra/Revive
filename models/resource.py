from pydantic import BaseModel, Field
from datetime import datetime, timezone
from typing import Optional, Dict, Any
from enum import Enum

class ServiceType(str, Enum):
    EC2="EC2"
    LAMBDA="LAMBDA"
    S3="S3"

class ResourceStatus(str, Enum):
    HEALTHY = "HEALTHY"
    UNHEALTHY = "UNHEALTHY"
    DEGRADED = "DEGRADED"
    UNKNOWN = "UNKNOWN"

class Resource(BaseModel):
    resource_id: str
    service_type: ServiceType
    region: str
    resource_arn: Optional[str] = None
    status: ResourceStatus = ResourceStatus.HEALTHY
    monitoring_enabled: bool =True
    active_incident_id: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))