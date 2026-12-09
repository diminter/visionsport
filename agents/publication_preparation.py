"""Prepare immutable publication editions and exact preview files."""

import argparse
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path

from agents.facebook_publisher import (
    FACEBOOK_PAGE_ID, ContentType, MediaAsset, PublicationMode, PublicationRequest,
    PublisherPolicy, prepare_publication, publication_key,
)
from agents.supabase_connection import check_connection
from brand.launch_banner import render_banner
from config.supabase import SupabaseConfig
from database.supabase_client import SupabaseClient, SupabaseError
from database.supabase_drafts import PublicationDraft, SupabaseDraftRepository, parse_schedule, validate_identity
from database.supabase_storage import StoredMedia, SupabaseStorage

ROOT = Path(__file__).resolve().parents[1]
LAUNCH_CONTENT_ID = "vision-sport-launch"
LAUNCH_TITLE = "VISION SPORT | A New Vision of Sports"
PREVIEW_DIR = ROOT / "publication-preview"


def make_request(
    draft: PublicationDraft, image: bytes | None, *, live: bool = False, approval_reference: str | None = None,
) -> PublicationRequest:
    return PublicationRequest(
        content_id=draft.content_id, edition=draft.edition, message=draft.message,
        scheduled_at=draft.scheduled_at, idempotency_key=draft.publication_key,
        target_platform=draft.platform, destination_page_id=draft.page_id,
        content_type=ContentType.IMAGE if image is not None else ContentType.TEXT,
        image=MediaAsset(data=image) if image is not None else None,
        mode=PublicationMode.LIVE if live else PublicationMode.DRY_RUN, approval_reference=approval_reference,
    )


def prepare_draft(
    repository: SupabaseDraftRepository, storage: SupabaseStorage, *, content_id: str, edition: str,
    title: str, message: str, scheduled_at: datetime, image: bytes | None = None,
) -> PublicationDraft:
    validate_identity(content_id, edition)
    if not title.strip():
        raise SupabaseError("draft_title_required")
    key = publication_key(content_id, edition, "facebook", FACEBOOK_PAGE_ID)
    initial = PublicationDraft(content_id, edition, title, message, scheduled_at, "facebook", FACEBOOK_PAGE_ID, key, "")
    request = make_request(initial, image)
    prepared = prepare_publication(request, PublisherPolicy())
    media = None
    if image is not None:
        digest = hashlib.sha256(image).hexdigest()
        extension = "png" if prepared.mime_type == "image/png" else "jpg"
        media = StoredMedia("social-banners", f"{key}/{digest}.{extension}", prepared.mime_type, digest)
    draft = PublicationDraft(
        content_id, edition, title, message, scheduled_at, "facebook", FACEBOOK_PAGE_ID, key,
        prepared.fingerprint, media, len(image) if image is not None else None,
    )
    existing = repository.load(content_id, edition)
    if existing is not None and existing != draft:
        raise SupabaseError("edition_is_immutable")
    if media is not None:
        if existing is None:
            try:
                stored = storage.upload(media.bucket, key, image, media.content_type)
                if stored != media:
                    raise SupabaseError("media_metadata_mismatch")
            except SupabaseError as error:
                # The gateway may report an existing immutable object as 400 or 409.
                if error.status not in (400, 409):
                    raise
        if storage.download(media) != image:
            raise SupabaseError("media_integrity_mismatch")
    repository.save(draft)
    return draft


def write_summary(summary: str) -> None:
    print(summary, end="")
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as file:
            file.write(summary)


def write_preview(draft: PublicationDraft, image: bytes, path: Path = PREVIEW_DIR) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "message.txt").write_bytes(draft.message.encode("utf-8"))
    (path / "banner.png").write_bytes(image)
    metadata = {
        "content_id": draft.content_id, "edition": draft.edition, "title": draft.title,
        "scheduled_at": draft.scheduled_at.isoformat(), "platform": draft.platform,
        "page_id": draft.page_id, "publication_key": draft.publication_key,
        "fingerprint": draft.fingerprint, "image_sha256": hashlib.sha256(image).hexdigest(),
    }
    (path / "preview.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepare the Vision Sport launch draft.")
    parser.add_argument("--preview-only", action="store_true", help="Render an offline image and message without Supabase.")
    args = parser.parse_args()
    try:
        image = render_banner()
        message = (ROOT / "brand" / "launch_message.txt").read_text(encoding="utf-8").removesuffix("\n")
        if args.preview_only:
            PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
            (PREVIEW_DIR / "message.txt").write_bytes(message.encode("utf-8"))
            (PREVIEW_DIR / "banner.png").write_bytes(image)
            print("Offline preview saved in publication-preview.")
            return 0
        client = SupabaseClient(SupabaseConfig.from_env())
        check_connection(client)
        draft = prepare_draft(
            SupabaseDraftRepository(client), SupabaseStorage(client), content_id=LAUNCH_CONTENT_ID,
            edition=os.getenv("PUBLICATION_EDITION", ""), title=LAUNCH_TITLE, message=message,
            scheduled_at=parse_schedule(os.getenv("PUBLICATION_SCHEDULE_UTC", "")), image=image,
        )
        write_preview(draft, image)
        write_summary(
            "## Publication draft prepared\n\n"
            f"- Content ID: `{draft.content_id}`\n- Edition: `{draft.edition}`\n"
            f"- Schedule: `{draft.scheduled_at.isoformat()}`\n- Fingerprint: `{draft.fingerprint}`\n"
            "- Editorial approval: required\n"
        )
    except Exception:
        print("Preparation failed. Check Supabase connectivity, UTC schedule, edition immutability, and media integrity.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
