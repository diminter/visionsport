"""Run one explicitly authorized publication from a stored edition."""

import os
from dataclasses import dataclass

from agents.facebook_publisher import FacebookPublisher, PublicationStatus, PublisherPolicy, prepare_publication
from agents.publication_preparation import make_request, write_summary
from agents.supabase_connection import check_connection
from config.facebook import FacebookConfig
from config.supabase import SupabaseConfig
from database.supabase_approvals import SupabaseApprovalRepository
from database.supabase_client import SupabaseClient, SupabaseError
from database.supabase_drafts import SupabaseDraftRepository, validate_identity
from database.supabase_publication_registry import SupabasePublicationRegistry
from database.supabase_storage import SupabaseStorage
from publishers.facebook import FacebookClient, Transport

LIVE_CONFIRMATION = "PUBLISH VISION SPORT"
SAFE_REASONS = {
    "draft_not_found", "fingerprint_mismatch", "media_integrity_mismatch", "live_disabled",
    "approval_required", "invalid_approval", "approval_check_failed", "registry_unavailable",
    "invalid_destination", "publication_not_due", "missing_permissions", "page_mismatch",
    "invalid_token", "expired_token", "authentication", "access_denied", "timeout",
    "reconciliation_required", "publication_key_claimed", "post_id_missing",
    "outcome_persistence_failed", "published", "validated_offline", "rate_limited",
    "schema_mismatch", "bucket_mismatch", "authentication_failed", "network_error",
}


@dataclass(frozen=True)
class LifecycleResult:
    status: PublicationStatus
    reason: str
    verification: str = "not_requested"


def execute_publication(
    client: SupabaseClient, *, content_id: str, edition: str, approval_reference: str,
    policy: PublisherPolicy, live: bool = False, confirmation: str = "",
    owner_gate: bool = False, facebook: FacebookConfig | None = None, transport: Transport | None = None,
) -> LifecycleResult:
    if live and (
        policy.auto_publish_enabled is not True or policy.dry_run is not False
        or confirmation != LIVE_CONFIRMATION or owner_gate is not True
    ):
        return LifecycleResult(PublicationStatus.BLOCKED, "live_disabled")
    if live and not approval_reference.strip():
        return LifecycleResult(PublicationStatus.BLOCKED, "approval_required")

    try:
        validate_identity(content_id, edition)
        check_connection(client)
        drafts = SupabaseDraftRepository(client)
        draft = drafts.load(content_id, edition)
        if draft is None:
            return LifecycleResult(PublicationStatus.BLOCKED, "draft_not_found")
        image = SupabaseStorage(client).download(draft.media) if draft.media else None
        if image is not None and len(image) != draft.size_bytes:
            return LifecycleResult(PublicationStatus.BLOCKED, "media_integrity_mismatch")
        request = make_request(draft, image, live=live, approval_reference=approval_reference)
        if prepare_publication(request, policy).fingerprint != draft.fingerprint:
            return LifecycleResult(PublicationStatus.BLOCKED, "fingerprint_mismatch")
    except SupabaseError as exc:
        reason = "media_integrity_mismatch" if exc.code == "integrity_mismatch" else exc.code
        return LifecycleResult(PublicationStatus.BLOCKED, reason)
    except Exception:
        return LifecycleResult(PublicationStatus.BLOCKED, "draft_validation_failed")

    registry = SupabasePublicationRegistry(client)
    approvals = SupabaseApprovalRepository(client)

    def authorize_dispatch(_request, fingerprint):
        if fingerprint != draft.fingerprint:
            raise SupabaseError("fingerprint_mismatch")
        return drafts.authorize_dispatch(draft, approval_reference)

    result = FacebookPublisher(
        policy=policy, config=facebook if live else None, registry=registry,
        approval_lookup=approvals.lookup, transport=transport, authorize_dispatch=authorize_dispatch,
    ).execute(request)
    verification = "not_requested"
    if result.status is PublicationStatus.PUBLISHED and result.post_id is not None and facebook is not None:
        try:
            verified = FacebookClient(facebook, transport=transport, timeout=policy.timeout).verify_post(result.post_id)
        except Exception:
            verified = False
        verification = "verified" if verified else "operator_review_required"
    return LifecycleResult(result.status, result.reason, verification)


def main() -> int:
    try:
        policy = PublisherPolicy.from_env()
        live = os.getenv("PUBLICATION_MODE") == "live"
        confirmation = os.getenv("PUBLICATION_CONFIRMATION", "")
        gate = os.getenv("VS_005_LIVE_AUTHORIZED") == "true"
        if live and (not policy.auto_publish_enabled or policy.dry_run or not gate or confirmation != LIVE_CONFIRMATION):
            result = LifecycleResult(PublicationStatus.BLOCKED, "live_disabled")
        else:
            result = execute_publication(
                SupabaseClient(SupabaseConfig.from_env()), content_id=os.getenv("PUBLICATION_CONTENT_ID", ""),
                edition=os.getenv("PUBLICATION_EDITION", ""), approval_reference=os.getenv("PUBLICATION_APPROVAL", ""),
                policy=policy, live=live, confirmation=confirmation, owner_gate=gate,
                facebook=FacebookConfig.from_env() if live else None,
            )
    except Exception:
        result = LifecycleResult(PublicationStatus.BLOCKED, "configuration_or_workflow_failure")

    reason = result.reason if result.reason in SAFE_REASONS else "check_workflow_or_operator_review"
    try:
        write_summary(
            "## Facebook publication\n\n"
            f"- Status: {result.status}\n- Reason: {reason}\n- Read-back verification: {result.verification}\n"
        )
    except OSError:
        print("Could not write the job summary.")
        return 1
    return 0 if result.status in (PublicationStatus.DRY_RUN, PublicationStatus.PUBLISHED) else 1


if __name__ == "__main__":
    raise SystemExit(main())
