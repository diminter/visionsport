"""Prepare Facebook posts and enforce live publication gates."""

import hashlib
import io
import json
import math
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from PIL import Image

from agents.facebook_connection import check_connection
from config.facebook import FacebookConfig
from config.marketing import CampaignCategory
from database.publication_registry import (
    InMemoryPublicationRegistry, PublicationReconciliationRequired, PublicationRegistry, RegistryState,
)
from publishers.facebook import FacebookAPIError, FacebookClient, FacebookPublication, Transport

FACEBOOK_PAGE_ID = "1482824814918153"
MAX_IMAGE_BYTES = 10_000_000
MAX_IMAGE_PIXELS = 20_000_000
IMAGE_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg"}


class PublicationMode(StrEnum):
    DRY_RUN = "dry_run"
    LIVE = "live"


class PublicationStatus(StrEnum):
    DRY_RUN = "dry_run"
    BLOCKED = "blocked"
    INVALID = "invalid"
    DUPLICATE = "duplicate"
    PUBLISHED = "published"
    FAILED = "failed"
    PUBLISH_UNKNOWN = "publish_unknown"


class ContentType(StrEnum):
    TEXT = "text"
    IMAGE = "image"


@dataclass(frozen=True)
class MediaAsset:
    path: Path | None = field(default=None, repr=False)
    data: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ApprovalRecord:
    reference: str
    fingerprint: str
    approved_by: str
    approved_at: datetime
    expires_at: datetime
    revoked: bool = False


@dataclass(frozen=True)
class PublicationRequest:
    content_id: str
    edition: str
    content_type: ContentType
    message: str = field(repr=False)
    scheduled_at: datetime
    idempotency_key: str
    target_platform: str = "facebook"
    destination_page_id: str = FACEBOOK_PAGE_ID
    mode: PublicationMode = PublicationMode.DRY_RUN
    image: MediaAsset | None = None
    approval_reference: str | None = None
    campaign_category: CampaignCategory | None = None


@dataclass(frozen=True)
class PublicationResult:
    status: PublicationStatus
    reason: str
    fingerprint: str | None = field(default=None, repr=False)
    post_id: str | None = field(default=None, repr=False)
    photo_id: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class PublisherPolicy:
    auto_publish_enabled: bool = False
    dry_run: bool = True
    max_image_bytes: int = MAX_IMAGE_BYTES
    timeout: float = 10.0

    def __post_init__(self) -> None:
        if type(self.max_image_bytes) is not int or not 1 <= self.max_image_bytes <= MAX_IMAGE_BYTES:
            raise ValueError("Invalid Facebook image size limit.")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("Invalid Facebook request timeout.")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "PublisherPolicy":
        source = os.environ if env is None else env
        return cls(
            auto_publish_enabled=source.get("AUTO_PUBLISH_ENABLED", "").strip().lower() == "true",
            dry_run=source.get("DRY_RUN", "").strip().lower() != "false",
        )


@dataclass(frozen=True, repr=False)
class PreparedPublication:
    fingerprint: str
    image: bytes | None
    mime_type: str | None


class InvalidPublication(ValueError):
    """Validation failure with a fixed reason code."""


def _digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode("ascii")).hexdigest()


def publication_key(content_id: str, edition: str, platform: str, page_id: str) -> str:
    return _digest(content_id, edition, platform, page_id)


def _utc(value: object) -> bool:
    return isinstance(value, datetime) and value.utcoffset() == timedelta(0)


def _read_image(asset: MediaAsset, limit: int) -> tuple[bytes, str]:
    try:
        if asset.data is not None and asset.path is None:
            data = asset.data
        elif asset.data is None and asset.path is not None and asset.path.is_file():
            with asset.path.open("rb") as file:
                data = file.read(limit + 1)
        else:
            raise InvalidPublication("invalid_image")
        if len(data) > limit:
            raise InvalidPublication("image_too_large")
        with Image.open(io.BytesIO(data), formats=list(IMAGE_TYPES)) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS or getattr(image, "is_animated", False):
                raise InvalidPublication("invalid_image")
            mime_type = IMAGE_TYPES[image.format]
            image.verify()
        with Image.open(io.BytesIO(data), formats=list(IMAGE_TYPES)) as image:
            image.load()
        return data, mime_type
    except (OSError, SyntaxError, Image.DecompressionBombError):
        raise InvalidPublication("invalid_image") from None


def prepare_publication(request: PublicationRequest, policy: PublisherPolicy) -> PreparedPublication:
    if not isinstance(request.mode, PublicationMode):
        raise InvalidPublication("invalid_mode")
    if request.target_platform != "facebook" or request.destination_page_id != FACEBOOK_PAGE_ID:
        raise InvalidPublication("invalid_destination")
    if not _utc(request.scheduled_at):
        raise InvalidPublication("invalid_schedule")
    if not all(isinstance(value, str) and value.strip() for value in (request.content_id, request.edition)):
        raise InvalidPublication("invalid_content_identity")
    if request.idempotency_key != publication_key(
        request.content_id, request.edition, request.target_platform, request.destination_page_id,
    ):
        raise InvalidPublication("invalid_idempotency_key")
    if not isinstance(request.message, str) or not request.message.strip():
        raise InvalidPublication("invalid_message")
    try:
        request.message.encode("utf-8")
    except UnicodeError:
        raise InvalidPublication("invalid_message") from None

    image, mime_type = None, None
    if request.content_type is ContentType.IMAGE and isinstance(request.image, MediaAsset):
        image, mime_type = _read_image(request.image, policy.max_image_bytes)
    elif request.content_type is not ContentType.TEXT or request.image is not None:
        raise InvalidPublication("invalid_content_type")

    image_hash = hashlib.sha256(image).hexdigest() if image is not None else ""
    parts = (request.idempotency_key, request.content_type, request.message, request.scheduled_at.isoformat(), image_hash)
    if request.campaign_category is not None:
        if not isinstance(request.campaign_category, CampaignCategory):
            raise InvalidPublication("invalid_campaign_category")
        parts += (request.campaign_category,)
    fingerprint = _digest(*parts)
    return PreparedPublication(fingerprint, image, mime_type)


def _valid_approval(
    approval: ApprovalRecord | None, request: PublicationRequest, fingerprint: str, now: datetime,
) -> bool:
    return (
        isinstance(approval, ApprovalRecord)
        and approval.reference == request.approval_reference
        and bool(approval.approved_by.strip())
        and approval.revoked is False
        and approval.fingerprint == fingerprint
        and _utc(approval.approved_at)
        and _utc(approval.expires_at)
        and approval.approved_at <= now < approval.expires_at
    )


def _definite_rejection(error: FacebookAPIError) -> bool:
    return error.status in (401, 403, 429) or (
        error.status == 400
        and error.meta_code is not None
        and error.code in ("authentication", "access_denied", "rate_limited")
    )


class FacebookPublisher:
    def __init__(
        self, *, policy: PublisherPolicy | None = None,
        config: FacebookConfig | None = None,
        registry: PublicationRegistry | None = None,
        approval_lookup: Callable[[str], ApprovalRecord | None] | None = None,
        transport: Transport | None = None,
        authorize_dispatch: Callable[[PublicationRequest, str], str | None] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._policy = PublisherPolicy.from_env() if policy is None else policy
        self._config = config
        self._registry = registry
        self._approval_lookup = approval_lookup
        self._transport = transport
        self._authorize_dispatch = authorize_dispatch
        self._clock = clock

    def execute(self, request: PublicationRequest) -> PublicationResult:
        try:
            prepared = prepare_publication(request, self._policy)
        except InvalidPublication as exc:
            return PublicationResult(PublicationStatus.INVALID, str(exc))
        except Exception:
            return PublicationResult(PublicationStatus.INVALID, "content_validation_failed")

        if request.mode is PublicationMode.DRY_RUN:
            return PublicationResult(PublicationStatus.DRY_RUN, "validated_offline", prepared.fingerprint)
        if self._policy.auto_publish_enabled is not True:
            return PublicationResult(PublicationStatus.BLOCKED, "publishing_disabled")
        if self._policy.dry_run is not False:
            return PublicationResult(PublicationStatus.BLOCKED, "dry_run_required")

        registry = self._registry
        if (
            not isinstance(registry, PublicationRegistry)
            or isinstance(registry, InMemoryPublicationRegistry)
            or registry.durable is not True
        ):
            return PublicationResult(PublicationStatus.BLOCKED, "durable_registry_required")
        config = self._config
        if config is None or config.page_id != request.destination_page_id:
            return PublicationResult(PublicationStatus.BLOCKED, "invalid_destination")
        if not request.approval_reference or self._approval_lookup is None:
            return PublicationResult(PublicationStatus.BLOCKED, "approval_required")

        try:
            now = self._clock()
            if request.scheduled_at > now:
                return PublicationResult(PublicationStatus.BLOCKED, "publication_not_due")
            approval = self._approval_lookup(request.approval_reference)
            if not _valid_approval(approval, request, prepared.fingerprint, now):
                return PublicationResult(PublicationStatus.BLOCKED, "invalid_approval")
        except Exception:
            return PublicationResult(PublicationStatus.BLOCKED, "approval_check_failed")

        try:
            client = FacebookClient(config, transport=self._transport, timeout=self._policy.timeout)
            connection = check_connection(config, client, now=self._clock().timestamp())
        except Exception:
            return PublicationResult(PublicationStatus.BLOCKED, "connection_check_failed")
        if connection.diagnostic:
            return PublicationResult(PublicationStatus.BLOCKED, connection.diagnostic.classification)
        if connection.missing_permissions or "pages_show_list" not in connection.available_scopes:
            return PublicationResult(PublicationStatus.BLOCKED, "missing_permissions")
        if not connection.passed or connection.page_id != request.destination_page_id:
            return PublicationResult(PublicationStatus.BLOCKED, "page_not_verified")

        try:
            # Recheck the recorded approval after network calls and before claiming a write.
            approval = self._approval_lookup(request.approval_reference)
            if not _valid_approval(approval, request, prepared.fingerprint, self._clock()):
                return PublicationResult(PublicationStatus.BLOCKED, "invalid_approval")
        except Exception:
            return PublicationResult(PublicationStatus.BLOCKED, "approval_check_failed")

        key = request.idempotency_key
        try:
            if self._authorize_dispatch is None:
                claim_id = registry.claim(key, prepared.fingerprint)
            else:
                claim_id = self._authorize_dispatch(request, prepared.fingerprint)
            if claim_id is None:
                existing = registry.lookup(key)
                if existing and existing.state in (RegistryState.ATTEMPTED, RegistryState.UNKNOWN):
                    return PublicationResult(PublicationStatus.PUBLISH_UNKNOWN, "reconciliation_required")
                return PublicationResult(PublicationStatus.DUPLICATE, "publication_key_claimed")
            if self._authorize_dispatch is None:
                registry.record_attempt(key, claim_id)
        except PublicationReconciliationRequired:
            return PublicationResult(PublicationStatus.BLOCKED, "reconciliation_required")
        except Exception:
            return PublicationResult(PublicationStatus.BLOCKED, "registry_unavailable")

        return self._publish(client, request, prepared, registry, claim_id)

    def _publish(
        self, client: FacebookClient, request: PublicationRequest, prepared: PreparedPublication,
        registry: PublicationRegistry, claim_id: str,
    ) -> PublicationResult:
        publication = FacebookPublication(None)
        try:
            if prepared.image is None:
                publication = client.publish_text(request.message)
            else:
                publication = client.publish_photo(request.message, prepared.image, prepared.mime_type)
        except FacebookAPIError as exc:
            status = PublicationStatus.FAILED if _definite_rejection(exc) else PublicationStatus.PUBLISH_UNKNOWN
            reason = exc.code
        except Exception:
            status, reason = PublicationStatus.PUBLISH_UNKNOWN, "unexpected_write_error"
        else:
            if publication.post_id is None:
                status, reason = PublicationStatus.PUBLISH_UNKNOWN, "post_id_missing"
            else:
                status, reason = PublicationStatus.PUBLISHED, "published"

        states = {
            PublicationStatus.FAILED: RegistryState.FAILED,
            PublicationStatus.PUBLISH_UNKNOWN: RegistryState.UNKNOWN,
            PublicationStatus.PUBLISHED: RegistryState.PUBLISHED,
        }
        try:
            registry.record_outcome(
                request.idempotency_key, claim_id, states[status],
                post_id=publication.post_id, photo_id=publication.photo_id, reason=reason,
            )
        except Exception:
            return PublicationResult(
                PublicationStatus.PUBLISH_UNKNOWN, "outcome_persistence_failed",
                post_id=publication.post_id, photo_id=publication.photo_id,
            )
        return PublicationResult(status, reason, post_id=publication.post_id, photo_id=publication.photo_id)


def main() -> int:
    """Offline smoke test for the manual workflow."""
    request = PublicationRequest(
        content_id="offline-demo", edition="1", content_type=ContentType.TEXT,
        message="Vision Sport dry run ⚽", scheduled_at=datetime.now(UTC),
        idempotency_key=publication_key("offline-demo", "1", "facebook", FACEBOOK_PAGE_ID),
    )
    result = FacebookPublisher(policy=PublisherPolicy()).execute(request)
    summary = (
        "## Facebook publisher dry run\n"
        f"- Result: {result.status}\n"
        f"- Validation: {result.reason}\n"
        "- Mode: offline\n"
        "- Meta write requests: 0\n"
    )
    print(summary, end="")
    if summary_path := os.getenv("GITHUB_STEP_SUMMARY"):
        try:
            with open(summary_path, "a", encoding="utf-8") as file:
                file.write(summary)
        except OSError:
            print("Could not write the GitHub Actions job summary.")
            return 1
    return 0 if result.status is PublicationStatus.DRY_RUN else 1


if __name__ == "__main__":
    raise SystemExit(main())
