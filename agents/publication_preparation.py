"""Prepare immutable publication editions and exact preview files."""

import argparse
import io
import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image

from agents.facebook_publisher import (
    FACEBOOK_PAGE_ID, MAX_IMAGE_BYTES, ContentType, InvalidPublication, MediaAsset, PublicationMode, PublicationRequest,
    PublisherPolicy, prepare_publication, publication_key,
)
from agents.supabase_connection import check_connection
from brand.launch_banner import render_banner
from config.marketing import CampaignCategory
from config.supabase import SupabaseConfig, SupabaseConfigurationError
from database.supabase_client import SupabaseClient, SupabaseError
from database.supabase_drafts import PublicationDraft, SupabaseDraftRepository, parse_schedule, validate_identity
from database.supabase_storage import StoredMedia, SupabaseStorage
from providers.publication_media import EXTENSIONS, TEMPLATES, ManualUpload, MediaPreparationError, MediaSource, TemplateGenerated, read_local_file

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
        campaign_category=draft.campaign_category,
    )


@dataclass(frozen=True)
class PreparedDraft:
    draft: PublicationDraft
    image: bytes | None = field(repr=False)


def build_draft(
    *, content_id: str, edition: str, title: str, message: str, scheduled_at: datetime,
    media_source: MediaSource | None = None,
    campaign_category: CampaignCategory | None = None,
) -> PreparedDraft:
    """Validate an input edition and return the exact bytes for preview and persistence."""
    image = media_source.prepare() if media_source else None
    return _build_draft(content_id=content_id, edition=edition, title=title, message=message,
                        scheduled_at=scheduled_at, image=image, campaign_category=campaign_category)


def _launch_message() -> str:
    return (ROOT / "brand" / "launch_message.txt").read_text(encoding="utf-8").removesuffix("\n")


def _build_draft(
    *, content_id: str, edition: str, title: str, message: str, scheduled_at: datetime, image: bytes | None,
    campaign_category: CampaignCategory | None = None,
) -> PreparedDraft:
    validate_identity(content_id, edition)
    if not title.strip() or "\x00" in title:
        raise SupabaseError("draft_title_required")
    if "\x00" in message:
        raise InvalidPublication("invalid_message")
    if content_id == LAUNCH_CONTENT_ID and edition == "1" and (
        title != LAUNCH_TITLE or message != _launch_message() or image != render_banner() or campaign_category is not None
    ):
        raise SupabaseError("launch_edition_reserved")
    key = publication_key(content_id, edition, "facebook", FACEBOOK_PAGE_ID)
    initial = PublicationDraft(
        content_id, edition, title, message, scheduled_at, "facebook", FACEBOOK_PAGE_ID, key, "",
        campaign_category=campaign_category,
    )
    request = make_request(initial, image)
    prepared = prepare_publication(request, PublisherPolicy())
    media = None
    if image is not None:
        digest = hashlib.sha256(image).hexdigest()
        extension = "png" if prepared.mime_type == "image/png" else "jpg"
        media = StoredMedia("social-banners", f"{key}/{digest}.{extension}", prepared.mime_type, digest)
    draft = PublicationDraft(
        content_id, edition, title, message, scheduled_at, "facebook", FACEBOOK_PAGE_ID, key,
        prepared.fingerprint, media, len(image) if image is not None else None, campaign_category,
    )
    return PreparedDraft(draft, image)


def persist_draft(prepared: PreparedDraft, repository: SupabaseDraftRepository, storage: SupabaseStorage) -> PublicationDraft:
    draft, image = prepared.draft, prepared.image
    media = draft.media
    existing = repository.load(draft.content_id, draft.edition)
    if existing is not None and existing != draft:
        raise SupabaseError("edition_is_immutable")
    if media is not None:
        if existing is None:
            try:
                stored = storage.upload(media.bucket, draft.publication_key, image, media.content_type)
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


def prepare_draft(
    repository: SupabaseDraftRepository, storage: SupabaseStorage, *, content_id: str, edition: str,
    title: str, message: str, scheduled_at: datetime, image: bytes | None = None,
    campaign_category: CampaignCategory | None = None,
) -> PublicationDraft:
    """Preserve the existing bytes-based preparation API."""
    prepared = _build_draft(content_id=content_id, edition=edition, title=title, message=message,
                            scheduled_at=scheduled_at, image=image, campaign_category=campaign_category)
    return persist_draft(prepared, repository, storage)


def write_summary(summary: str) -> None:
    print(summary, end="")
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as file:
            file.write(summary)


def write_preview(draft: PublicationDraft, image: bytes | None, path: Path = PREVIEW_DIR) -> None:
    path.mkdir(parents=True, exist_ok=True)
    metadata_path = path / "preview.json"
    # The manifest is the completion marker. Remove prior outputs before writing it.
    metadata_path.unlink(missing_ok=True)
    for name in ("message.txt", "banner.png", "banner.jpg"):
        (path / name).unlink(missing_ok=True)

    image_info = None
    if image is not None:
        with Image.open(io.BytesIO(image)) as decoded:
            extension = ".png" if decoded.format == "PNG" else ".jpg"
            image_file = f"banner{extension}"
            image_info = {
                "image_filename": image_file, "image_sha256": hashlib.sha256(image).hexdigest(),
                "image_width": decoded.width, "image_height": decoded.height,
                "image_mime_type": Image.MIME[decoded.format], "image_size_bytes": len(image),
            }
        (path / image_file).write_bytes(image)

    (path / "message.txt").write_bytes(draft.message.encode("utf-8"))
    metadata = {
        "content_id": draft.content_id, "edition": draft.edition, "title": draft.title,
        "scheduled_at": draft.scheduled_at.isoformat(), "platform": draft.platform,
        "page_id": draft.page_id, "publication_key": draft.publication_key,
        "fingerprint": draft.fingerprint, "campaign_category": draft.campaign_category,
        **(image_info or dict.fromkeys((
            "image_filename", "image_sha256", "image_width", "image_height", "image_mime_type", "image_size_bytes",
        ))),
    }
    metadata_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")


VALIDATION_MESSAGES = {
    "invalid_campaign_category": "Select a supported marketing category.",
    "unknown_template": "Select a supported visual template.",
    "unsafe_file_path": "Select a local, nonlinked file inside the working directory.",
    "file_unavailable": "Check that the selected local file exists and is readable.",
    "file_too_large": "The selected file exceeds the supported size limit.",
    "unsupported_image_extension": "Use a .png, .jpg, or .jpeg image.",
    "image_format_mismatch": "The file extension must match the decoded image format.",
    "invalid_image": "Select a valid, complete PNG or JPEG image.",
    "invalid_image_size": "Select a nonempty image of at most 10 MB.",
    "image_dimensions_or_animation": "Use a static image of at most 20 million pixels.",
    "normalized_image_too_large": "The final image exceeds 10 MB. Export a smaller source and try again.",
    "invalid_draft_identity": "Use a lowercase content ID and edition with digits, hyphens, or underscores.",
    "invalid_utc_schedule": "Supply an ISO 8601 UTC schedule using Z or +00:00.",
    "invalid_schedule": "Supply a UTC schedule.",
    "draft_title_required": "Enter a valid title.",
    "invalid_message": "Save a nonempty publication message in UTF-8.",
    "launch_edition_reserved": "Edition 1 of the launch is reserved. Use edition 2 or a new content ID.",
    "edition_is_immutable": "The edition already exists with different content. Choose a new edition.",
    "media_integrity_mismatch": "Stored media verification failed. Review the asset before retrying.",
}


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepare a Vision Sport publication draft.")
    parser.add_argument("--content-id")
    parser.add_argument("--edition")
    parser.add_argument("--title")
    parser.add_argument("--message-file")
    parser.add_argument("--category", type=CampaignCategory, choices=list(CampaignCategory))
    media_options = parser.add_mutually_exclusive_group()
    media_options.add_argument("--image-file")
    media_options.add_argument("--template", choices=tuple(TEMPLATES))
    media_options.add_argument("--text-only", action="store_true")
    media_options.add_argument("--template-generated", action="store_true", help="Use the original Pillow banner.")
    parser.add_argument("--normalize-4x5", action="store_true", help="Fit the entire image onto a 1080 × 1350 canvas.")
    parser.add_argument("--scheduled-at")
    parser.add_argument("--preview-only", action="store_true", help="Validate and preview offline without credentials.")
    args = parser.parse_args()
    if args.normalize_4x5 and not args.image_file:
        parser.error("--normalize-4x5 requires --image-file")
    custom = any((args.content_id, args.title, args.message_file, args.image_file, args.category, args.template, args.text_only))
    if custom and not any((args.image_file, args.template, args.template_generated, args.text_only)):
        parser.error("Select --image-file, --template, --template-generated, or --text-only for a custom draft")
    try:
        if args.image_file:
            extension = Path(args.image_file).suffix
            if extension.lower() not in EXTENSIONS:
                raise MediaPreparationError("unsupported_image_extension")
            source = ManualUpload(
                read_local_file(args.image_file, root=Path.cwd(), limit=MAX_IMAGE_BYTES), extension, args.normalize_4x5,
            )
        elif args.text_only:
            source = None
        else:
            source = TemplateGenerated(args.template or "launch")
        message = (
            read_local_file(args.message_file, root=Path.cwd(), limit=256 * 1024).decode("utf-8-sig")
            if args.message_file else _launch_message()
        )
        schedule = args.scheduled_at or os.getenv("PUBLICATION_SCHEDULE_UTC")
        scheduled_at = (
            datetime.now(UTC) if schedule is None and args.preview_only and not custom else parse_schedule(schedule)
        )
        edition = args.edition or os.getenv("PUBLICATION_EDITION") or ("1" if args.preview_only and not custom else "")
        prepared = build_draft(
            content_id=args.content_id or LAUNCH_CONTENT_ID, edition=edition, title=args.title or LAUNCH_TITLE,
            message=message, scheduled_at=scheduled_at, media_source=source, campaign_category=args.category,
        )
        draft = prepared.draft
        if not args.preview_only:
            client = SupabaseClient(SupabaseConfig.from_env())
            check_connection(client)
            draft = persist_draft(prepared, SupabaseDraftRepository(client), SupabaseStorage(client))
        write_preview(draft, prepared.image, PREVIEW_DIR)
        summary = (
            "## Publication draft preview\n\n" if args.preview_only else "## Publication draft prepared\n\n"
        ) + (
            f"- Content ID: `{draft.content_id}`\n- Edition: `{draft.edition}`\n"
            f"- Schedule: `{draft.scheduled_at.isoformat()}`\n- Fingerprint: `{draft.fingerprint}`\n"
            "- Editorial approval: required\n"
        )
        if args.preview_only:
            print(summary, end="")
        else:
            write_summary(summary)
    except SupabaseConfigurationError:
        print("Preparation failed. Configure the Supabase backend environment before saving.")
        return 1
    except UnicodeError:
        print("Preparation failed. Save the message and title in UTF-8.")
        return 1
    except (MediaPreparationError, InvalidPublication, SupabaseError) as exc:
        print("Preparation failed. " + VALIDATION_MESSAGES.get(str(exc), "Check the approved schema and storage configuration."))
        return 1
    except Exception:
        print("Preparation failed. Check local files and Supabase connectivity.")
        return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
