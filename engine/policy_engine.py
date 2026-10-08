from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional
from models.healing_policy import HealingPolicy, Severity
from models.resource import ServiceType
from models.incident import Incident
from engine.exceptions.policy_engine_exceptions import *

class PolicyEngine:
    def __init__(self):
        # Maps policy_id -> HealingPolicy
        self._policies: Dict[str, HealingPolicy] = {}

    def register_policy(self, policy: HealingPolicy) -> None:
        self._policies[policy.policy_id] = policy
    
    def get_policy(self, policy_id: str) -> Optional[HealingPolicy]:
        return self._policies.get(policy_id)
    
    def find_matching_policy(self, service_type: ServiceType, failure_type: str) -> HealingPolicy:
        for policy in self._policies.values():
            if policy.service_type == service_type and policy.failure_type == failure_type and policy.enabled:
                return policy
        raise PolicyNotFoundError(f"No policy found for service type {service_type} and failure type {failure_type}")
    
    def can_execute(self, policy: HealingPolicy, current_attempts: int, last_attempt_time: Optional[datetime] = None) -> bool:
        if not policy.enabled:
            return False

        if current_attempts >= policy.max_attempts:
            raise MaxAttemptsExceededError(f"Policy {policy.policy_id} has been executed {current_attempts} times")
        
        if last_attempt_time is not None:
            if(datetime.now(timezone.utc) - last_attempt_time).total_seconds() < policy.cooldown_seconds:
                raise CooldownActiveError(f"Policy {policy.policy_id} is on cooldown")
            
        return True