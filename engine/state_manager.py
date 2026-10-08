from models import incident
from datetime import datetime, timezone
from typing import Dict, Set, Optional
from models.incident import Incident, IncidentStatus
from engine.exceptions.state_manager_exceptions import InvalidStateTransitionError

class StateManager:
    VALID_TRANSITIONS: Dict[IncidentStatus, Set[IncidentStatus]] = {
        IncidentStatus.DETECTED: {
            IncidentStatus.DIAGNOSING,
            IncidentStatus.FAILED
        },
        IncidentStatus.DIAGNOSING: {
            IncidentStatus.REMEDIATING,
            IncidentStatus.ESCALATED,
            IncidentStatus.FAILED
        },
        IncidentStatus.REMEDIATING: {
            IncidentStatus.VERIFYING,
            IncidentStatus.ESCALATED,
            IncidentStatus.FAILED
        },
        IncidentStatus.VERIFYING: {
            IncidentStatus.RECOVERED,
            IncidentStatus.REMEDIATING,
            IncidentStatus.ESCALATED,
            IncidentStatus.FAILED
        },
        IncidentStatus.ESCALATED: {
            IncidentStatus.REMEDIATING,
            IncidentStatus.FAILED
        }
    }

    @staticmethod
    def is_valid_transition(current_status: IncidentStatus, target_status: IncidentStatus) -> bool:
        allowed_transitions = StateManager.VALID_TRANSITIONS.get(current_status, set())
        return target_status in allowed_transitions
    
    @staticmethod
    def transition(incident: Incident, target_status: IncidentStatus) -> Incident:
        if(StateManager.is_valid_transition(incident.status, target_status)==True):
            incident.status=target_status
            incident.updated_at=datetime.now(timezone.utc)

            if(target_status==IncidentStatus.RECOVERED or target_status==IncidentStatus.FAILED):
                incident.resolved_at=datetime.now(timezone.utc)
            
            return incident
        
        raise InvalidStateTransitionError(
            f"Invalid transition from {incident.status} to {target_status}"
        )
