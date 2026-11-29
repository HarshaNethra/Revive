"""
Lambda Service Adapter
======================
S3 self-healing focuses on **configuration compliance** and Lambda self-healing
focuses on **version/alias rollback** rather than code modification.

Diagnosis:
  Collects error rate, invocation count, duration, current function version,
  alias configuration, and known-good version availability via the Lambda API
  and CloudWatch metrics.

Remediation:
  Level 1 — Roll back the function alias to the known-good version.
  Level 2 — Throttle the function via reserved concurrency to stop the bleeding,
             then roll back.

Verification:
  Confirms the alias points exclusively to the expected known-good version,
  the function state is Active, and (optionally) a test invocation succeeds
  and the error rate has recovered below threshold.

IMPORTANT: The adapter never modifies Lambda source code or deletes versions.
"""

import json
import boto3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from botocore.exceptions import ClientError

from adapters.base import BaseServiceAdapter
from models.resource import Resource, ServiceType
from models.healing_policy import HealingPolicy
from models.recovery_attempt import RecoveryAttempt


class LambdaAdapter(BaseServiceAdapter):
    """
    Service adapter for AWS Lambda.

    ``resource.metadata`` drives the adapter's behaviour:
      alias_name                  – alias to manage (default: "live")
      known_good_version          – explicit version to roll back to (optional)
      error_rate_threshold_pct    – max acceptable error % after remediation (default: 5.0)
      verify_invocation           – bool: invoke the function during verification (default: False)
      test_payload                – dict sent as the test invocation payload
      safe_reserved_concurrency   – int: concurrency cap applied at Level 2
      require_cloudwatch_verify   – bool: fail verification if CW metrics unavailable
    """

    def __init__(
        self,
        lambda_client: Any = None,
        cloudwatch_client: Any = None,
        region_name: str = "ap-south-2",
    ) -> None:
        self.region_name = region_name
        self.lambda_client = lambda_client or boto3.client("lambda", region_name=region_name)
        self.cloudwatch_client = cloudwatch_client or boto3.client("cloudwatch", region_name=region_name)

    @property
    def servicetype(self) -> ServiceType:
        return ServiceType.LAMBDA

    @property
    def service_type(self) -> ServiceType:
        return ServiceType.LAMBDA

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
        Inspect the Lambda function and return a health/compliance report.

        Returns a dict with:
          function_name               – resolved function name or ARN
          alias_name                  – alias being managed
          current_version             – version the alias currently points to
          known_good_version          – version to roll back to (if available)
          known_good_version_available– True when a rollback target exists
          available_versions          – all published numeric versions
          invocations / errors        – raw CloudWatch counts (last 5 min)
          error_rate_pct              – calculated error percentage
          avg_duration_ms             – average invocation duration
          function_state              – e.g. "Active", "Pending"
          last_update_status          – e.g. "Successful", "Failed"
          diagnostics_errors          – list of non-fatal API errors encountered
        """
        ctx = context or {}
        function_name = self._resolve_function_name(resource)
        alias_name = self._resolve_alias_name(resource, ctx)
        diagnostics_errors: List[str] = []

        func_config = self._safe_get_function_configuration(function_name, diagnostics_errors)
        alias_info = self._safe_get_alias(function_name, alias_name, diagnostics_errors)
        published_versions = self._safe_list_published_versions(function_name, diagnostics_errors)

        alias_version = alias_info.get("FunctionVersion") if alias_info else None
        current_version = alias_version or func_config.get("Version")

        known_good_version = self._resolve_known_good_version(
            ctx=ctx,
            resource=resource,
            current_alias_version=alias_version,
            published_versions=published_versions,
        )

        metrics = self._collect_invocation_metrics(function_name, ctx, diagnostics_errors)

        return {
            "resource_id":                resource.resource_id,
            "service_type":               ServiceType.LAMBDA.value,
            "failure_type":               failure_type,
            "function_name":              function_name,
            "alias_name":                 alias_name,
            "current_version":            current_version,
            "alias_version":              alias_version,
            "routing_config":             alias_info.get("RoutingConfig") if alias_info else None,
            "known_good_version":         known_good_version,
            "known_good_version_available": known_good_version is not None,
            "available_versions":         published_versions,
            "function_state":             func_config.get("State"),
            "last_update_status":         func_config.get("LastUpdateStatus"),
            "invocations":                metrics["invocations"],
            "errors":                     metrics["errors"],
            "error_rate_pct":             metrics["error_rate_pct"],
            "avg_duration_ms":            metrics["avg_duration_ms"],
            "diagnostics_errors":         diagnostics_errors,
        }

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
        Restore the Lambda function to a known-good state.

        Level 1 — Roll back the alias to the known-good version.
        Level 2 — Throttle via reserved concurrency, then roll back.
        """
        level = attempt.recovery_level

        if level == 1:
            return self._remediate_level1(resource, attempt)
        elif level >= 2:
            return self._remediate_level2(resource, attempt)
        return False

    def _remediate_level1(self, resource: Resource, attempt: RecoveryAttempt) -> bool:
        """Roll back the alias to the known-good version."""
        function_name = self._resolve_function_name(resource)
        return self._rollback_alias(resource, attempt, function_name)

    def _remediate_level2(self, resource: Resource, attempt: RecoveryAttempt) -> bool:
        """Throttle the function first, then roll back the alias."""
        function_name = self._resolve_function_name(resource)

        # Step 1 — throttle
        concurrency = resource.metadata.get("safe_reserved_concurrency")
        if concurrency is not None:
            try:
                self.lambda_client.put_function_concurrency(
                    FunctionName=function_name,
                    ReservedConcurrentExecutions=int(concurrency),
                )
            except (ClientError, ValueError, TypeError) as exc:
                attempt.error = f"Failed to set reserved concurrency on '{function_name}': {exc}"
                return False

        # Step 2 — rollback
        return self._rollback_alias(resource, attempt, function_name)

    def _rollback_alias(
        self,
        resource: Resource,
        attempt: RecoveryAttempt,
        function_name: str,
    ) -> bool:
        """Point the alias exclusively at the known-good version."""
        alias_name = self._resolve_alias_name(resource)
        diag_errors: List[str] = []

        alias_info = self._safe_get_alias(function_name, alias_name, diag_errors)
        if not alias_info:
            attempt.error = (
                f"Cannot rollback: alias '{alias_name}' not found for '{function_name}'. "
                f"{'; '.join(diag_errors)}".strip()
            )
            return False

        current_alias_version = alias_info.get("FunctionVersion")
        published_versions = self._safe_list_published_versions(function_name, diag_errors)
        known_good_version = self._resolve_known_good_version(
            ctx=attempt.diagnostic_output or {},
            resource=resource,
            current_alias_version=current_alias_version,
            published_versions=published_versions,
        )

        if not known_good_version:
            attempt.error = f"No known-good version available to rollback '{function_name}'."
            return False

        has_routing_weights = bool(
            (alias_info.get("RoutingConfig") or {}).get("AdditionalVersionWeights")
        )

        # Idempotency: already at target with no weighted routing
        if str(current_alias_version) == str(known_good_version) and not has_routing_weights:
            self._record_attempt_output(attempt, {
                "action":            "ROLLBACK_ALIAS",
                "alias_name":        alias_name,
                "previous_version":  current_alias_version,
                "target_version":    str(known_good_version),
                "already_at_target": True,
            })
            return True

        update_kwargs: Dict[str, Any] = {
            "FunctionName":    function_name,
            "Name":            alias_name,
            "FunctionVersion": str(known_good_version),
        }
        if has_routing_weights:
            update_kwargs["RoutingConfig"] = {"AdditionalVersionWeights": {}}

        try:
            self.lambda_client.update_alias(**update_kwargs)
        except ClientError as exc:
            attempt.error = f"Failed to update alias '{alias_name}' to version '{known_good_version}': {exc}"
            return False

        self._record_attempt_output(attempt, {
            "action":            "ROLLBACK_ALIAS",
            "alias_name":        alias_name,
            "previous_version":  current_alias_version,
            "target_version":    str(known_good_version),
            "already_at_target": False,
        })
        return True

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
        Confirm the function has recovered.

        Checks (all must pass):
          1. Alias points exclusively to the expected known-good version.
          2. Function state is Active, LastUpdateStatus is not Failed.
          3. (Optional) A test invocation returns HTTP 200 with no FunctionError.
          4. Post-remediation error rate is below threshold.
        """
        function_name = self._resolve_function_name(resource)
        alias_name = self._resolve_alias_name(resource)
        diag = attempt.diagnostic_output or {}

        expected_version = diag.get("target_version") or resource.metadata.get("known_good_version")
        if not expected_version:
            attempt.error = "Verification failed: no expected known-good version to verify against."
            return False

        # 1 — alias version
        try:
            alias_info = self.lambda_client.get_alias(FunctionName=function_name, Name=alias_name)
        except ClientError as exc:
            attempt.error = f"Verification failed reading alias '{alias_name}': {exc}"
            return False

        active_version = alias_info.get("FunctionVersion")
        if str(active_version) != str(expected_version):
            attempt.error = (
                f"Expected version '{expected_version}' on alias '{alias_name}', "
                f"but found '{active_version}'."
            )
            return False

        additional_weights = (alias_info.get("RoutingConfig") or {}).get("AdditionalVersionWeights") or {}
        if additional_weights:
            attempt.error = f"Alias '{alias_name}' still has weighted routing: {additional_weights}"
            return False

        # 2 — function state
        try:
            config = self.lambda_client.get_function_configuration(
                FunctionName=function_name,
                Qualifier=str(expected_version),
            )
        except ClientError as exc:
            attempt.error = f"Verification failed reading function configuration: {exc}"
            return False

        if config.get("State") and config["State"] != "Active":
            attempt.error = f"Function state is '{config['State']}', expected 'Active'."
            return False
        if config.get("LastUpdateStatus") == "Failed":
            attempt.error = "Function LastUpdateStatus is 'Failed'."
            return False

        # 3 — optional test invocation
        if self._should_verify_invocation(resource, policy):
            if not self._verify_test_invocation(resource, attempt, function_name, alias_name):
                return False

        # 4 — error rate
        if not self._verify_error_rate_recovered(resource, attempt, function_name):
            return False

        return True

    # ------------------------------------------------------------------
    # Private helpers — CloudWatch metrics
    # ------------------------------------------------------------------

    def _collect_invocation_metrics(
        self,
        function_name: str,
        ctx: Dict[str, Any],
        diagnostics_errors: List[str],
    ) -> Dict[str, float]:
        # Use values from context if already supplied (e.g. from CloudWatch alarm)
        if "invocations" in ctx or "errors" in ctx or "error_rate_pct" in ctx:
            invocations = float(ctx.get("invocations", 0))
            errors = float(ctx.get("errors", 0))
            error_rate_pct = float(
                ctx.get("error_rate_pct",
                        (errors / invocations * 100.0) if invocations > 0 else 0.0)
            )
            return {
                "invocations":    invocations,
                "errors":         errors,
                "error_rate_pct": round(error_rate_pct, 2),
                "avg_duration_ms": round(float(ctx.get("avg_duration_ms", 0.0)), 2),
            }

        end_time = datetime.now(timezone.utc)
        start_time = end_time - timedelta(minutes=5)
        invocations = self._get_metric_sum(function_name, "Invocations", start_time, end_time, diagnostics_errors)
        errors = self._get_metric_sum(function_name, "Errors", start_time, end_time, diagnostics_errors)
        avg_duration_ms = self._get_metric_average(function_name, "Duration", start_time, end_time, diagnostics_errors)
        error_rate_pct = (errors / invocations * 100.0) if invocations > 0 else 0.0

        return {
            "invocations":    invocations,
            "errors":         errors,
            "error_rate_pct": round(error_rate_pct, 2),
            "avg_duration_ms": round(avg_duration_ms, 2),
        }

    def _get_metric_sum(
        self,
        function_name: str,
        metric_name: str,
        start_time: datetime,
        end_time: datetime,
        diagnostics_errors: List[str],
    ) -> float:
        try:
            response = self.cloudwatch_client.get_metric_statistics(
                Namespace="AWS/Lambda",
                MetricName=metric_name,
                Dimensions=[{"Name": "FunctionName", "Value": function_name}],
                StartTime=start_time,
                EndTime=end_time,
                Period=300,
                Statistics=["Sum"],
            )
            return float(sum(dp.get("Sum", 0.0) for dp in response.get("Datapoints", [])))
        except ClientError as exc:
            diagnostics_errors.append(f"CloudWatch {metric_name} error: {exc}")
            return 0.0

    def _get_metric_average(
        self,
        function_name: str,
        metric_name: str,
        start_time: datetime,
        end_time: datetime,
        diagnostics_errors: List[str],
    ) -> float:
        try:
            response = self.cloudwatch_client.get_metric_statistics(
                Namespace="AWS/Lambda",
                MetricName=metric_name,
                Dimensions=[{"Name": "FunctionName", "Value": function_name}],
                StartTime=start_time,
                EndTime=end_time,
                Period=300,
                Statistics=["Average"],
            )
            datapoints = response.get("Datapoints", [])
            if not datapoints:
                return 0.0
            return float(sum(dp.get("Average", 0.0) for dp in datapoints) / len(datapoints))
        except ClientError as exc:
            diagnostics_errors.append(f"CloudWatch {metric_name} error: {exc}")
            return 0.0

    # ------------------------------------------------------------------
    # Private helpers — verification
    # ------------------------------------------------------------------

    def _verify_test_invocation(
        self,
        resource: Resource,
        attempt: RecoveryAttempt,
        function_name: str,
        alias_name: str,
    ) -> bool:
        payload = resource.metadata.get("test_payload", {"health_check": True})
        try:
            response = self.lambda_client.invoke(
                FunctionName=function_name,
                Qualifier=alias_name,
                Payload=json.dumps(payload).encode("utf-8"),
            )
        except ClientError as exc:
            attempt.error = f"Verification invocation failed: {exc}"
            return False

        if response.get("StatusCode") != 200 or response.get("FunctionError"):
            attempt.error = (
                f"Verification invocation unhealthy "
                f"(StatusCode={response.get('StatusCode')}, "
                f"FunctionError={response.get('FunctionError')})."
            )
            return False
        return True

    def _verify_error_rate_recovered(
        self,
        resource: Resource,
        attempt: RecoveryAttempt,
        function_name: str,
    ) -> bool:
        threshold_pct = float(resource.metadata.get("error_rate_threshold_pct", 5.0))
        start_time = attempt.started_at or (datetime.now(timezone.utc) - timedelta(minutes=5))
        end_time = datetime.now(timezone.utc)
        if (end_time - start_time).total_seconds() < 60:
            start_time = end_time - timedelta(minutes=1)

        diag_errors: List[str] = []
        invocations = self._get_metric_sum(function_name, "Invocations", start_time, end_time, diag_errors)
        errors = self._get_metric_sum(function_name, "Errors", start_time, end_time, diag_errors)

        if diag_errors and resource.metadata.get("require_cloudwatch_verify", False):
            attempt.error = f"CloudWatch verification failed: {'; '.join(diag_errors)}"
            return False

        if invocations > 0:
            error_rate_pct = (errors / invocations) * 100.0
            if error_rate_pct > threshold_pct:
                attempt.error = (
                    f"Post-remediation error rate {error_rate_pct:.2f}% exceeds "
                    f"threshold {threshold_pct:.2f}%."
                )
                return False

        return True

    # ------------------------------------------------------------------
    # Private helpers — resolution
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_function_name(resource: Resource) -> str:
        return resource.resource_arn or resource.resource_id

    @staticmethod
    def _resolve_alias_name(resource: Resource, ctx: Optional[Dict[str, Any]] = None) -> str:
        if ctx and ctx.get("alias_name"):
            return str(ctx["alias_name"])
        return str(resource.metadata.get("alias_name", "live"))

    @staticmethod
    def _resolve_known_good_version(
        ctx: Dict[str, Any],
        resource: Resource,
        current_alias_version: Optional[str],
        published_versions: List[str],
    ) -> Optional[str]:
        # Explicit override wins
        if ctx.get("known_good_version"):
            return str(ctx["known_good_version"])
        if resource.metadata.get("known_good_version"):
            return str(resource.metadata["known_good_version"])

        # Fall back to the highest published version that isn't the current one
        candidates = [v for v in published_versions if v != current_alias_version]
        if not candidates:
            return None
        numeric = [int(v) for v in candidates if v.isdigit()]
        if numeric:
            return str(max(numeric))
        return candidates[-1]

    @staticmethod
    def _should_verify_invocation(resource: Resource, policy: HealingPolicy) -> bool:
        if resource.metadata.get("verify_invocation"):
            return True
        return "INVOKE" in (policy.verification_action or "").upper()

    @staticmethod
    def _record_attempt_output(attempt: RecoveryAttempt, data: Dict[str, Any]) -> None:
        if attempt.diagnostic_output is None:
            attempt.diagnostic_output = data
        else:
            attempt.diagnostic_output.update(data)

    # ------------------------------------------------------------------
    # Private helpers — safe API wrappers
    # ------------------------------------------------------------------

    def _safe_get_function_configuration(
        self,
        function_name: str,
        diagnostics_errors: List[str],
    ) -> Dict[str, Any]:
        try:
            return self.lambda_client.get_function_configuration(FunctionName=function_name)
        except ClientError as exc:
            diagnostics_errors.append(f"get_function_configuration error: {exc}")
            return {}

    def _safe_get_alias(
        self,
        function_name: str,
        alias_name: str,
        diagnostics_errors: List[str],
    ) -> Dict[str, Any]:
        try:
            return self.lambda_client.get_alias(FunctionName=function_name, Name=alias_name)
        except ClientError as exc:
            diagnostics_errors.append(f"get_alias error: {exc}")
            return {}

    def _safe_list_published_versions(
        self,
        function_name: str,
        diagnostics_errors: List[str],
    ) -> List[str]:
        try:
            versions: List[str] = []
            marker: Optional[str] = None
            while True:
                kwargs: Dict[str, Any] = {"FunctionName": function_name}
                if marker:
                    kwargs["Marker"] = marker
                response = self.lambda_client.list_versions_by_function(**kwargs)
                for item in response.get("Versions", []):
                    ver = item.get("Version")
                    if ver and ver != "$LATEST":
                        versions.append(ver)
                marker = response.get("NextMarker")
                if not marker:
                    break
            return versions
        except ClientError as exc:
            diagnostics_errors.append(f"list_versions_by_function error: {exc}")
            return []
