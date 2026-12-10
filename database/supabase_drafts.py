"""Immutable draft records and transactional publication authorization."""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode
from uuid import UUID

from config.marketing import CampaignCategory
from database.publication_registry import PublicationReconciliationRequired
from database.supabase_client import SupabaseClient, SupabaseError
from database.supabase_storage import StoredMedia


@dataclass(frozen=True)
class PublicationDraft:
    content_id: str
    edition: str
    title: str
    message: str = field(repr=False)
    scheduled_at: datetime
    platform: str
    page_id: str
    publication_key: str
    fingerprint: str
    media: StoredMedia | None = None
    size_bytes: int | None = None
    campaign_category: CampaignCategory | None = None


def validate_identity(content_id: str, edition: str) -> None:
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", value) for value in (content_id, edition)):
        raise SupabaseError("invalid_draft_identity")


def parse_schedule(value: str) -> datetime:
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.utcoffset() != timedelta(0):
            raise ValueError
        return timestamp.astimezone(UTC)
    except (ValueError, TypeError):
        raise SupabaseError("invalid_utc_schedule") from None


class SupabaseDraftRepository:
    def __init__(self, client: SupabaseClient, *, market_id: str | None = None) -> None:
        self._client = client
        self._market_id = market_id

    def save(self, draft: PublicationDraft) -> None:
        media = draft.media
        fields = {
            "p_content_id": draft.content_id, "p_edition": draft.edition, "p_key": draft.publication_key,
            "p_fingerprint": draft.fingerprint, "p_title": draft.title, "p_message": draft.message,
            "p_scheduled_at": draft.scheduled_at.isoformat(), "p_platform": draft.platform,
            "p_page_id": draft.page_id, "p_image_sha256": media.sha256 if media else None,
            "p_object_path": media.object_path if media else None, "p_content_type": media.content_type if media else None,
            "p_size_bytes": draft.size_bytes,
        }
        function = "vs_save_publication_draft"
        if draft.campaign_category is not None:
            function = "vs_save_marketing_draft"
            fields["p_category"] = draft.campaign_category.value
        if self._market_id is not None:
            function = "vs_save_market_draft"
            fields = {"p_draft": fields, "p_market": self._market_id}
        if self._client.rpc(function, fields) is not True:
            raise SupabaseError("invalid_draft_response")

    def load(self, content_id: str, edition: str) -> PublicationDraft | None:
        validate_identity(content_id, edition)
        filters = {"content_id": f"eq.{content_id}", "edition": f"eq.{edition}"}
        query = urlencode({
            **filters, "publication_key": "not.is.null", "limit": 1,
            "select": "content_id,edition,title,message,scheduled_at,platform,destination_page_id,publication_key,fingerprint,image_sha256,campaign_category",
        })
        rows = self._client.json("GET", f"/rest/v1/content_items?{query}")
        if rows == []:
            return None
        try:
            row = self._one(rows)
            if row["content_id"] != content_id or row["edition"] != edition:
                raise ValueError
            key, fingerprint = row["publication_key"], row["fingerprint"]
            if not all(re.fullmatch(r"[a-f0-9]{64}", value) for value in (key, fingerprint)):
                raise ValueError
            media, size = self._load_media(filters, key, row["image_sha256"])
            category = row.get("campaign_category")
            return PublicationDraft(
                content_id, edition, row["title"], row["message"], parse_schedule(row["scheduled_at"]),
                row["platform"], row["destination_page_id"], key, fingerprint, media, size,
                CampaignCategory(category) if category is not None else None,
            )
        except (ValueError, TypeError, KeyError):
            raise SupabaseError("invalid_draft_response") from None

    def _load_media(self, filters: dict[str, str], key: str, checksum: str | None) -> tuple[StoredMedia | None, int | None]:
        if checksum is None:
            return None, None
        query = urlencode({
            **filters, "bucket": "eq.social-banners", "sha256": f"eq.{checksum}",
            "select": "bucket,object_path,content_type,sha256,size_bytes",
        })
        row = self._one(self._client.json("GET", f"/rest/v1/media_assets?{query}"))
        media = StoredMedia(row["bucket"], row["object_path"], row["content_type"], row["sha256"])
        if media.bucket != "social-banners" or media.sha256 != checksum or not media.object_path.startswith(f"{key}/"):
            raise ValueError
        if type(row["size_bytes"]) is not int or row["size_bytes"] < 1:
            raise ValueError
        return media, row["size_bytes"]

    @staticmethod
    def _one(rows: object) -> dict:
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise ValueError
        return rows[0]

    def authorize_dispatch(self, draft: PublicationDraft, approval_reference: str) -> str | None:
        try:
            result = self._client.rpc("vs_authorize_dispatch", {
                "p_content_id": draft.content_id, "p_edition": draft.edition, "p_key": draft.publication_key,
                "p_fingerprint": draft.fingerprint, "p_approval": approval_reference,
            })
        except SupabaseError as exc:
            if exc.status == 409:
                raise PublicationReconciliationRequired() from None
            raise
        if result is None:
            return None
        try:
            return str(UUID(result))
        except (ValueError, TypeError, AttributeError):
            raise SupabaseError("invalid_dispatch_response") from None
