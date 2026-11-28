from abc import ABC, abstractmethod
from typing import Dict, Any, Optional
from models.resource import Resource, ServiceType
from models.healing_policy import HealingPolicy
from models.recovery_attempt import RecoveryAttempt

class BaseServiceAdapter(ABC):
    @property
    @abstractmethod
    def servicetype(self) -> ServiceType:
        pass

    @abstractmethod
    def diagnose(self, resource: Resource, failure_type: str, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        pass

    @abstractmethod
    def remediate(self, resource: Resource, policy: HealingPolicy, attempt: RecoveryAttempt) -> bool:
        pass

    @abstractmethod
    def verify(self, resource: Resource, policy: HealingPolicy, attempt: RecoveryAttempt) -> bool:
        pass