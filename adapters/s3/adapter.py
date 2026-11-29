"""
S3 Service Adapter
==================
S3 self-healing focuses on **configuration compliance** rather than server-style
recovery.  It never touches object data.

Diagnosis — checks four compliance dimensions:
  1. Public-access block settings (must all be True)
  2. Server-side encryption (SSE-S3 or SSE-KMS required)
  3. Bucket policy presence (if a required policy is registered in metadata)
  4. Lifecycle configuration presence (if expected by metadata)

Remediation — restores each failing dimension to the expected state:
  1. Re-apply public-access block
  2. Apply SSE-S3 (AES256) encryption
  3. Re-apply the expected bucket policy (stored in resource.metadata)
  4. Re-apply the expected lifecycle rules (stored in resource.metadata)

Verification — re-runs the same checks performed in diagnosis and confirms
all previously failing dimensions are now compliant.

IMPORTANT: The adapter never deletes S3 objects.
"""

import json
import boto3
from typing import Dict, Any, Optional, List

from adapters.base import BaseServiceAdapter
from models.resource import Resource, ServiceType
from models.healing_policy import HealingPolicy
from models.recovery_attempt import RecoveryAttempt


# ---------------------------------------------------------------------------
# Compliance dimension keys (used in diagnosis & verification output)
# ---------------------------------------------------------------------------
DIM_PUBLIC_ACCESS  = "public_access_block"
DIM_ENCRYPTION     = "encryption"
DIM_BUCKET_POLICY  = "bucket_policy"
DIM_LIFECYCLE      = "lifecycle"


class S3Adapter(BaseServiceAdapter):
    """
    Service adapter for Amazon S3.

    ``resource.metadata`` drives the adapter's behaviour:
      bucket_name            – required; the S3 bucket name
      require_public_block   – bool (default True): enforce full public-access block
      require_encryption     – bool (default True): enforce SSE
      expected_policy        – dict | None: the full bucket-policy JSON that must
                               be present.  If None, policy presence is not checked.
      expected_lifecycle     – list | None: list of lifecycle rule dicts.  If None,
                               lifecycle configuration is not checked.
      kms_master_key_id      – str | None: when set, SSE-KMS is applied instead of
                               SSE-S3 (AES256).
    """

    def __init__(self, region: Optional[str] = None):
        self._region = region

    @property
    def servicetype(self) -> ServiceType:
        return ServiceType.S3

    # ------------------------------------------------------------------
    # Private client factory
    # ------------------------------------------------------------------

    def _s3(self):
        return boto3.client("s3", region_name=self._region)

    # ------------------------------------------------------------------
    # Internal helpers — diagnosis
    # ------------------------------------------------------------------

    def _check_public_access(self, s3, bucket: str) -> Dict[str, Any]:
        """Return the public-access-block configuration and a compliant flag."""
        try:
            resp = s3.get_public_access_block(Bucket=bucket)
            cfg = resp["PublicAccessBlockConfiguration"]
            compliant = all([
                cfg.get("BlockPublicAcls", False),
                cfg.get("IgnorePublicAcls", False),
                cfg.get("BlockPublicPolicy", False),
                cfg.get("RestrictPublicBuckets", False),
            ])
            return {"compliant": compliant, "current": cfg}
        except s3.exceptions.NoSuchPublicAccessBlockConfiguration:
            return {
                "compliant": False,
                "current": None,
                "note": "No public-access block configuration found",
            }
        except Exception as exc:
            return {"compliant": False, "error": str(exc)}

    def _check_encryption(self, s3, bucket: str) -> Dict[str, Any]:
        """Return the SSE configuration and a compliant flag."""
        try:
            resp = s3.get_bucket_encryption(Bucket=bucket)
            rules = resp["ServerSideEncryptionConfiguration"]["Rules"]
            compliant = any(
                r.get("ApplyServerSideEncryptionByDefault", {}).get("SSEAlgorithm")
                in ("AES256", "aws:kms")
                for r in rules
            )
            return {"compliant": compliant, "current": rules}
        except s3.exceptions.ServerSideEncryptionConfigurationNotFoundError:
            return {
                "compliant": False,
                "current": None,
                "note": "No SSE configuration found",
            }
        except Exception as exc:
            return {"compliant": False, "error": str(exc)}

    def _check_bucket_policy(self, s3, bucket: str, expected_policy: Optional[dict]) -> Dict[str, Any]:
        """
        If ``expected_policy`` is None, skip the check (not required).
        Otherwise, verify the current policy matches the expected one.
        """
        if expected_policy is None:
            return {"compliant": True, "skipped": True}

        try:
            resp = s3.get_bucket_policy(Bucket=bucket)
            current = json.loads(resp["Policy"])
            # Simple structural equality check — the engine may be extended
            # with a semantic comparator later.
            compliant = current == expected_policy
            return {"compliant": compliant, "current": current}
        except s3.exceptions.NoSuchBucketPolicy:
            return {
                "compliant": False,
                "current": None,
                "note": "No bucket policy found",
            }
        except Exception as exc:
            return {"compliant": False, "error": str(exc)}

    def _check_lifecycle(self, s3, bucket: str, expected_rules: Optional[list]) -> Dict[str, Any]:
        """
        If ``expected_rules`` is None, skip the check (not required).
        Otherwise, verify at least one lifecycle rule exists.
        """
        if expected_rules is None:
            return {"compliant": True, "skipped": True}

        try:
            resp = s3.get_bucket_lifecycle_configuration(Bucket=bucket)
            current_rules = resp.get("Rules", [])
            compliant = len(current_rules) > 0
            return {"compliant": compliant, "current": current_rules}
        except s3.exceptions.NoSuchLifecycleConfiguration:
            return {
                "compliant": False,
                "current": None,
                "note": "No lifecycle configuration found",
            }
        except Exception as exc:
            return {"compliant": False, "error": str(exc)}

    def _collect_violations(self, checks: Dict[str, Dict]) -> List[str]:
        return [dim for dim, result in checks.items() if not result.get("compliant", True)]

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
        Inspect the S3 bucket and return a compliance report.

        Returns a dict with:
          bucket               – bucket name
          failure_type         – forwarded from caller
          checks               – per-dimension compliance details
          violations           – list of non-compliant dimension keys
          compliant            – True only if zero violations
        """
        bucket = resource.metadata.get("bucket_name", resource.resource_id)
        expected_policy   = resource.metadata.get("expected_policy")
        expected_lifecycle = resource.metadata.get("expected_lifecycle")
        require_public    = resource.metadata.get("require_public_block", True)
        require_enc       = resource.metadata.get("require_encryption", True)

        s3 = self._s3()
        checks: Dict[str, Dict] = {}

        if require_public:
            checks[DIM_PUBLIC_ACCESS] = self._check_public_access(s3, bucket)
        if require_enc:
            checks[DIM_ENCRYPTION] = self._check_encryption(s3, bucket)
        checks[DIM_BUCKET_POLICY] = self._check_bucket_policy(s3, bucket, expected_policy)
        checks[DIM_LIFECYCLE]     = self._check_lifecycle(s3, bucket, expected_lifecycle)

        violations = self._collect_violations(checks)

        return {
            "resource_id":   resource.resource_id,
            "bucket":        bucket,
            "service_type":  "S3",
            "failure_type":  failure_type,
            "checks":        checks,
            "violations":    violations,
            "compliant":     len(violations) == 0,
        }

    # ------------------------------------------------------------------
    # Internal helpers — remediation
    # ------------------------------------------------------------------

    def _restore_public_access_block(self, s3, bucket: str) -> bool:
        try:
            s3.put_public_access_block(
                Bucket=bucket,
                PublicAccessBlockConfiguration={
                    "BlockPublicAcls":       True,
                    "IgnorePublicAcls":      True,
                    "BlockPublicPolicy":     True,
                    "RestrictPublicBuckets": True,
                },
            )
            return True
        except Exception:
            return False

    def _restore_encryption(self, s3, bucket: str, kms_key_id: Optional[str]) -> bool:
        if kms_key_id:
            sse_rule = {
                "ApplyServerSideEncryptionByDefault": {
                    "SSEAlgorithm":   "aws:kms",
                    "KMSMasterKeyID": kms_key_id,
                },
                "BucketKeyEnabled": True,
            }
        else:
            sse_rule = {
                "ApplyServerSideEncryptionByDefault": {
                    "SSEAlgorithm": "AES256"
                }
            }
        try:
            s3.put_bucket_encryption(
                Bucket=bucket,
                ServerSideEncryptionConfiguration={"Rules": [sse_rule]},
            )
            return True
        except Exception:
            return False

    def _restore_bucket_policy(self, s3, bucket: str, expected_policy: dict) -> bool:
        try:
            s3.put_bucket_policy(
                Bucket=bucket,
                Policy=json.dumps(expected_policy),
            )
            return True
        except Exception:
            return False

    def _restore_lifecycle(self, s3, bucket: str, expected_rules: list) -> bool:
        try:
            s3.put_bucket_lifecycle_configuration(
                Bucket=bucket,
                LifecycleConfiguration={"Rules": expected_rules},
            )
            return True
        except Exception:
            return False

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
        Restore every non-compliant configuration dimension to its expected state.

        The adapter reads the violations recorded in ``attempt.diagnostic_output``
        (set by the healing engine after diagnosis) so it only acts on the specific
        dimensions that are out of compliance.  If diagnostic output is absent, it
        remediates all dimensions enabled in ``resource.metadata``.

        Returns True only if every violated dimension was successfully restored.
        """
        bucket = resource.metadata.get("bucket_name", resource.resource_id)
        kms_key_id      = resource.metadata.get("kms_master_key_id")
        expected_policy  = resource.metadata.get("expected_policy")
        expected_lifecycle = resource.metadata.get("expected_lifecycle")
        require_public  = resource.metadata.get("require_public_block", True)
        require_enc     = resource.metadata.get("require_encryption", True)

        # Determine which dimensions need fixing
        diagnostic = attempt.diagnostic_output or {}
        violations: List[str] = diagnostic.get("violations", [])

        # If no violation list was recorded, default to remediating all enabled dims
        if not violations:
            violations = []
            if require_public:
                violations.append(DIM_PUBLIC_ACCESS)
            if require_enc:
                violations.append(DIM_ENCRYPTION)
            if expected_policy is not None:
                violations.append(DIM_BUCKET_POLICY)
            if expected_lifecycle is not None:
                violations.append(DIM_LIFECYCLE)

        s3 = self._s3()
        results: Dict[str, bool] = {}

        if DIM_PUBLIC_ACCESS in violations:
            results[DIM_PUBLIC_ACCESS] = self._restore_public_access_block(s3, bucket)

        if DIM_ENCRYPTION in violations:
            results[DIM_ENCRYPTION] = self._restore_encryption(s3, bucket, kms_key_id)

        if DIM_BUCKET_POLICY in violations and expected_policy is not None:
            results[DIM_BUCKET_POLICY] = self._restore_bucket_policy(s3, bucket, expected_policy)

        if DIM_LIFECYCLE in violations and expected_lifecycle is not None:
            results[DIM_LIFECYCLE] = self._restore_lifecycle(s3, bucket, expected_lifecycle)

        # Success only if every attempted fix succeeded
        return all(results.values()) if results else True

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
        Re-run the same compliance checks performed during diagnosis.
        Returns True if every dimension is now compliant.
        """
        result = self.diagnose(resource, "VERIFICATION", context=None)
        return result.get("compliant", False)
