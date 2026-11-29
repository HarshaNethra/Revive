"""
EC2 Service Adapter
===================
Uses AWS SSM Run Command to diagnose, remediate, and verify EC2 instances
without requiring SSH or open inbound ports.

Remediation levels (driven by attempt.recovery_level):
  Level 1 — Restart the application process (systemctl / service)
  Level 2 — Safe temporary-file cleanup (clears /tmp and journal logs)
  Level 3 — EC2 instance reboot via the EC2 API

Diagnosis:
  Collects memory %, disk %, process state, and application health via SSM.

Verification:
  Confirms the target process is running and the health endpoint is responding.
"""

import time
import boto3
from typing import Dict, Any, Optional

from adapters.base import BaseServiceAdapter
from models.resource import Resource, ServiceType
from models.healing_policy import HealingPolicy
from models.recovery_attempt import RecoveryAttempt


# ---------------------------------------------------------------------------
# SSM helpers
# ---------------------------------------------------------------------------

_SSM_POLL_INTERVAL = 5   # seconds between status polls
_SSM_MAX_WAIT      = 60  # seconds before we give up waiting for SSM output


def _run_ssm_command(ssm_client, instance_id: str, commands: list[str]) -> Dict[str, Any]:
    """
    Send a shell command to an EC2 instance via SSM Run Command and block
    until it completes (or times out).  Returns a dict with keys:
      status    – "Success" | "Failed" | "TimedOut" | "Cancelled"
      stdout    – captured standard output (str)
      stderr    – captured standard error (str)
    """
    response = ssm_client.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": commands},
    )
    command_id = response["Command"]["CommandId"]

    elapsed = 0
    while elapsed < _SSM_MAX_WAIT:
        time.sleep(_SSM_POLL_INTERVAL)
        elapsed += _SSM_POLL_INTERVAL
        result = ssm_client.get_command_invocation(
            CommandId=command_id,
            InstanceId=instance_id,
        )
        status = result["Status"]
        if status not in ("Pending", "InProgress", "Delayed"):
            return {
                "status": status,
                "stdout": result.get("StandardOutputContent", ""),
                "stderr": result.get("StandardErrorContent", ""),
            }

    return {"status": "TimedOut", "stdout": "", "stderr": "SSM command timed out"}


# ---------------------------------------------------------------------------
# EC2Adapter
# ---------------------------------------------------------------------------

class EC2Adapter(BaseServiceAdapter):
    """
    Service adapter for Amazon EC2.

    The adapter creates its own boto3 clients on demand so it works in any
    environment (local dev with mocked AWS, real AWS, LocalStack, etc.).
    Pass an explicit ``region`` or let boto3 use the environment / config file.
    """

    def __init__(self, region: Optional[str] = None):
        self._region = region

    @property
    def servicetype(self) -> ServiceType:
        return ServiceType.EC2

    # ------------------------------------------------------------------
    # Private client factories
    # ------------------------------------------------------------------

    def _ssm(self):
        return boto3.client("ssm", region_name=self._region)

    def _ec2(self):
        return boto3.client("ec2", region_name=self._region)

    # ------------------------------------------------------------------
    # Diagnosis
    # ------------------------------------------------------------------

    def diagnose(
        self,
        resource: Resource,
        failure_type: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Collect runtime health information from the EC2 instance via SSM.

        ``context`` may carry pre-collected values from CloudWatch to avoid
        redundant SSM calls:
          memory_pct    – memory utilisation 0-100
          disk_pct      – root-disk utilisation 0-100
          process_name  – the application process to check (e.g. "nginx")
          health_url    – HTTP URL to test application health (optional)
        """
        context = context or {}
        instance_id = resource.metadata.get("instance_id", resource.resource_id)
        process_name = context.get("process_name", "")
        health_url = context.get("health_url", "")

        diagnosis: Dict[str, Any] = {
            "resource_id": resource.resource_id,
            "instance_id": instance_id,
            "service_type": "EC2",
            "failure_type": failure_type,
        }

        # --- Memory & Disk (from context first, then SSM) ---
        if "memory_pct" in context and "disk_pct" in context:
            diagnosis["memory_utilization_pct"] = context["memory_pct"]
            diagnosis["disk_utilization_pct"] = context["disk_pct"]
        else:
            ssm = self._ssm()
            util_result = _run_ssm_command(
                ssm,
                instance_id,
                [
                    # Memory: used / total * 100
                    "MEM_PCT=$(free | awk '/^Mem:/{printf \"%.1f\", $3/$2*100}'); "
                    # Disk: use% for root filesystem
                    "DISK_PCT=$(df / | awk 'NR==2{print $5}' | tr -d '%'); "
                    "echo \"MEM_PCT=${MEM_PCT}\"; echo \"DISK_PCT=${DISK_PCT}\""
                ],
            )
            if util_result["status"] == "Success":
                for line in util_result["stdout"].splitlines():
                    if line.startswith("MEM_PCT="):
                        try:
                            diagnosis["memory_utilization_pct"] = float(line.split("=", 1)[1])
                        except ValueError:
                            pass
                    elif line.startswith("DISK_PCT="):
                        try:
                            diagnosis["disk_utilization_pct"] = float(line.split("=", 1)[1])
                        except ValueError:
                            pass
            diagnosis["util_ssm_status"] = util_result["status"]

        # --- Process state ---
        if process_name:
            ssm = self._ssm()
            proc_result = _run_ssm_command(
                ssm,
                instance_id,
                [f"systemctl is-active {process_name} 2>/dev/null || echo 'not-found'"],
            )
            proc_output = proc_result["stdout"].strip()
            diagnosis["process_name"] = process_name
            diagnosis["process_running"] = proc_output == "active"
            diagnosis["process_state"] = proc_output
        else:
            diagnosis["process_running"] = None   # unknown — no process name supplied
            diagnosis["process_state"] = "unknown"

        # --- Application health endpoint ---
        if health_url:
            ssm = self._ssm()
            health_result = _run_ssm_command(
                ssm,
                instance_id,
                [f"curl -sf --max-time 5 '{health_url}' > /dev/null && echo OK || echo FAILED"],
            )
            health_output = health_result["stdout"].strip()
            diagnosis["health_url"] = health_url
            diagnosis["health_check_status"] = "OK" if health_output == "OK" else "FAILED"
        else:
            diagnosis["health_check_status"] = "SKIPPED"

        return diagnosis

    # ------------------------------------------------------------------
    # Remediation
    # ------------------------------------------------------------------

    def remediate(
        self,
        resource: Resource,
        policy: HealingPolicy,
        attempt: RecoveryAttempt,
    ) -> bool:
        """
        Execute the remediation action for the given recovery level.

        Level 1 — Restart the application process via systemctl.
        Level 2 — Safe temporary-file cleanup (/tmp + journald logs).
        Level 3 — EC2 instance reboot via the EC2 API and wait for it to come back.
        """
        instance_id = resource.metadata.get("instance_id", resource.resource_id)
        process_name = resource.metadata.get("process_name", "")
        level = attempt.recovery_level

        if level == 1:
            return self._remediate_level1(instance_id, process_name)
        elif level == 2:
            return self._remediate_level2(instance_id, process_name)
        elif level >= 3:
            return self._remediate_level3(instance_id)
        else:
            return False

    def _remediate_level1(self, instance_id: str, process_name: str) -> bool:
        """Restart the application process."""
        if not process_name:
            return False

        ssm = self._ssm()
        result = _run_ssm_command(
            ssm,
            instance_id,
            [
                f"systemctl restart {process_name}",
                f"sleep 3",
                f"systemctl is-active {process_name}",
            ],
        )
        return result["status"] == "Success" and "active" in result["stdout"]

    def _remediate_level2(self, instance_id: str, process_name: str) -> bool:
        """Safe temporary-file cleanup then restart the application."""
        ssm = self._ssm()

        # Step 1: clean up tmp files and old journal logs
        cleanup_result = _run_ssm_command(
            ssm,
            instance_id,
            [
                # Remove files in /tmp older than 1 day (safe — no data loss)
                "find /tmp -mindepth 1 -mtime +1 -delete 2>/dev/null || true",
                # Vacuum systemd journal to last 100 MB
                "journalctl --vacuum-size=100M 2>/dev/null || true",
                "echo CLEANUP_DONE",
            ],
        )
        if cleanup_result["status"] != "Success":
            return False

        # Step 2: restart the app if a process name is known
        if process_name:
            restart_result = _run_ssm_command(
                ssm,
                instance_id,
                [
                    f"systemctl restart {process_name}",
                    "sleep 3",
                    f"systemctl is-active {process_name}",
                ],
            )
            return restart_result["status"] == "Success" and "active" in restart_result["stdout"]

        return True  # cleanup succeeded even without a known process

    def _remediate_level3(self, instance_id: str) -> bool:
        """Reboot the EC2 instance and wait for it to reach 'running' + SSM-ready."""
        ec2 = self._ec2()
        ec2.reboot_instances(InstanceIds=[instance_id])

        # Give the instance time to start shutting down before polling
        time.sleep(15)

        # Poll until 'running' (max ~5 min)
        waiter = ec2.get_waiter("instance_running")
        try:
            waiter.wait(
                InstanceIds=[instance_id],
                WaiterConfig={"Delay": 15, "MaxAttempts": 20},
            )
        except Exception:
            return False

        # Wait for SSM to be reachable after reboot
        ssm = self._ssm()
        for _ in range(12):  # up to 60 s
            time.sleep(5)
            try:
                info = ssm.describe_instance_information(
                    Filters=[{"Key": "InstanceIds", "Values": [instance_id]}]
                )
                if info["InstanceInformationList"]:
                    return True
            except Exception:
                pass

        return False

    # ------------------------------------------------------------------
    # Verification
    # ------------------------------------------------------------------

    def verify(
        self,
        resource: Resource,
        policy: HealingPolicy,
        attempt: RecoveryAttempt,
    ) -> bool:
        """
        Confirm the instance is healthy after remediation.

        Checks (all must pass):
          1. Target process is in 'active' state (if process_name is known).
          2. Health endpoint returns HTTP 2xx (if health_url is known).
          3. Memory and disk utilisation are below configured thresholds.
        """
        instance_id = resource.metadata.get("instance_id", resource.resource_id)
        process_name = resource.metadata.get("process_name", "")
        health_url = resource.metadata.get("health_url", "")
        mem_threshold = resource.metadata.get("memory_threshold_pct", 90)
        disk_threshold = resource.metadata.get("disk_threshold_pct", 90)

        ssm = self._ssm()

        # --- 1. Process check ---
        if process_name:
            proc_result = _run_ssm_command(
                ssm,
                instance_id,
                [f"systemctl is-active {process_name}"],
            )
            if proc_result["stdout"].strip() != "active":
                return False

        # --- 2. Health endpoint check ---
        if health_url:
            health_result = _run_ssm_command(
                ssm,
                instance_id,
                [f"curl -sf --max-time 5 '{health_url}' > /dev/null && echo OK || echo FAILED"],
            )
            if health_result["stdout"].strip() != "OK":
                return False

        # --- 3. Resource utilisation check ---
        util_result = _run_ssm_command(
            ssm,
            instance_id,
            [
                "MEM_PCT=$(free | awk '/^Mem:/{printf \"%.0f\", $3/$2*100}'); "
                "DISK_PCT=$(df / | awk 'NR==2{print $5}' | tr -d '%'); "
                "echo \"MEM_PCT=${MEM_PCT}\"; echo \"DISK_PCT=${DISK_PCT}\""
            ],
        )
        if util_result["status"] == "Success":
            mem_ok = disk_ok = True
            for line in util_result["stdout"].splitlines():
                if line.startswith("MEM_PCT="):
                    try:
                        if float(line.split("=", 1)[1]) >= mem_threshold:
                            mem_ok = False
                    except ValueError:
                        pass
                elif line.startswith("DISK_PCT="):
                    try:
                        if float(line.split("=", 1)[1]) >= disk_threshold:
                            disk_ok = False
                    except ValueError:
                        pass
            if not (mem_ok and disk_ok):
                return False

        return True