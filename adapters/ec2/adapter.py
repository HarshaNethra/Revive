from typing import Dict, Any, Optional
from adapters.base import BaseServiceAdapter
from models.resource import Resource, ServiceType
from models.healing_policy import HealingPolicy
from models.recovery_attempt import RecoveryAttempt

class EC2Adapter(BaseServiceAdapter):
    @property
    def service_type(self) -> ServiceType:
        return ServiceType.EC2
    
    def diagnose(self, resource: Resource, failure_type: str, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return {
            "resource_id": resource.resource_id,
            "service_type": "EC2",
            "failure_type": failure_type,
            "process_running": False, # or check from context/agent
            "memory_utilization_pct": context.get("memory_pct", 0) if context else 0,
            "disk_utilization_pct": context.get("disk_pct", 0) if context else 0,
            "health_check_status": "FAILED"
        }

    def remediate(self, resource: Resource, policy: HealingPolicy, attempt: RecoveryAttempt) -> bool:
        pass

    def verify(self, resource: Resource, policy: HealingPolicy, attempt: RecoveryAttempt) -> bool:
        pass