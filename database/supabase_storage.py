"""Private, content-addressed Supabase Storage operations."""

import hashlib
import io
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from PIL import Image

from database.supabase_client import SupabaseClient, SupabaseError

BUCKETS = ("brand-assets", "generated-comics", "social-banners")
FORMATS = {"image/png": ("PNG", "png"), "image/jpeg": ("JPEG", "jpg")}
MAX_BYTES = 10_000_000


@dataclass(frozen=True)
class StoragePolicy:
    max_bytes: int = MAX_BYTES
    retain_days: int = 30
    allow_delete: bool = False

    def __post_init__(self) -> None:
        if not 1 <= self.max_bytes <= MAX_BYTES or not 1 <= self.retain_days <= 36500:
            raise ValueError("Invalid storage policy.")


@dataclass(frozen=True)
class StoredMedia:
    bucket: str
    object_path: str
    content_type: str
    sha256: str


class SupabaseStorage:
    def __init__(self, client: SupabaseClient, *, policy: StoragePolicy = StoragePolicy()) -> None:
        self._client = client
        self._policy = policy

    def upload(self, bucket: str, namespace: str, data: bytes, content_type: str) -> StoredMedia:
        self._validate_media(data, content_type)
        digest = hashlib.sha256(data).hexdigest()
        media = StoredMedia(bucket, f"{namespace}/{digest}.{FORMATS[content_type][1]}", content_type, digest)
        path = self._path(media)
        self._client.request(
            "POST", f"/storage/v1/object/{path}", data=data,
            headers={"Content-Type": content_type, "x-upsert": "false"},
        )
        return media

    def download(self, media: StoredMedia) -> bytes:
        path = self._path(media)
        data = self._client.request("GET", f"/storage/v1/object/authenticated/{path}", limit=self._policy.max_bytes)
        if hashlib.sha256(data).hexdigest() != media.sha256:
            raise SupabaseError("integrity_mismatch")
        self._validate_media(data, media.content_type)
        return data

    def delete(self, media: StoredMedia, *, created_at: datetime, approved: bool) -> None:
        """Delete a single object after the trusted metadata and operator checks."""
        if self._policy.allow_delete is not True or approved is not True:
            raise SupabaseError("deletion_disabled")
        if created_at.utcoffset() is None or datetime.now(UTC) - created_at < timedelta(days=self._policy.retain_days):
            raise SupabaseError("retention_active")
        self._path(media)
        self._client.json("DELETE", f"/storage/v1/object/{media.bucket}", payload={"prefixes": [media.object_path]})

    @staticmethod
    def _path(media: StoredMedia) -> str:
        suffix = FORMATS.get(media.content_type)
        if (
            media.bucket not in BUCKETS or suffix is None
            or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}/[a-f0-9]{64}\.(png|jpg)", media.object_path)
            or not re.fullmatch(r"[a-f0-9]{64}", media.sha256)
            or media.object_path.split("/")[1] != f"{media.sha256}.{suffix[1]}"
        ):
            raise SupabaseError("invalid_object_path")
        return f"{media.bucket}/{media.object_path}"

    def _validate_media(self, data: bytes, content_type: str) -> None:
        if not data or len(data) > self._policy.max_bytes or content_type not in FORMATS:
            raise SupabaseError("invalid_media")
        try:
            with Image.open(io.BytesIO(data), formats=[FORMATS[content_type][0]]) as image:
                if image.width * image.height > 20_000_000 or getattr(image, "is_animated", False):
                    raise SupabaseError("invalid_media")
                image.verify()
            with Image.open(io.BytesIO(data), formats=[FORMATS[content_type][0]]) as image:
                image.load()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            raise SupabaseError("invalid_media") from None
