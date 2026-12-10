import hashlib
import io
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image, PngImagePlugin

import agents.publication_preparation as preparation
from agents.facebook_publisher import ApprovalRecord, _valid_approval
from agents.publication_preparation import build_draft, make_request
from database.supabase_client import SupabaseError
from providers.publication_media import MAX_IMAGE_BYTES, ManualUpload, MediaPreparationError, TemplateGenerated, read_local_file

NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)


@pytest.fixture
def local_dir():
    # Normal directory permissions also work in restricted Windows workspaces.
    root = Path.cwd() / "publication-preview"
    root.mkdir(exist_ok=True)
    directory = root / uuid4().hex
    directory.mkdir()
    try:
        yield directory
    finally:
        for path in directory.iterdir():
            path.unlink()
        directory.rmdir()


def sample(format="PNG", *, size=(32, 16), color="#FF0000", **kwargs):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format=format, **kwargs)
    return output.getvalue()


@pytest.mark.parametrize(("format", "extension"), [("PNG", ".png"), ("JPEG", ".jpeg")])
def test_valid_custom_format(format, extension):
    result = ManualUpload(sample(format), extension).prepare()
    with Image.open(io.BytesIO(result)) as decoded:
        assert decoded.format == format and decoded.size == (32, 16)


@pytest.mark.parametrize(("data", "extension", "code"), [
    (b"nothing", ".gif", "unsupported_image_extension"),
    (sample("PNG"), ".jpg", "image_format_mismatch"),
    (sample("PNG")[:40], ".png", "invalid_image"),
    (b"x" * (MAX_IMAGE_BYTES + 1), ".png", "invalid_image_size"),
])
def test_invalid_media(data, extension, code):
    with pytest.raises(MediaPreparationError, match=code):
        ManualUpload(data, extension).prepare()


def test_exif_orientation_is_normalized_and_removed():
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = "metadata must not survive"
    result = ManualUpload(sample("JPEG", exif=exif), ".jpg").prepare()
    with Image.open(io.BytesIO(result)) as decoded:
        assert decoded.size == (16, 32)
        assert not decoded.getexif()


def test_metadata_is_removed_from_png():
    text = PngImagePlugin.PngInfo()
    text.add_text("Comment", "synthetic metadata")
    result = ManualUpload(sample(pnginfo=text), ".png").prepare()
    with Image.open(io.BytesIO(result)) as decoded:
        assert "Comment" not in decoded.info


def test_animation_is_rejected():
    stream = io.BytesIO()
    original = Image.new("RGB", (4, 4), "red")
    original.save(stream, format="PNG", save_all=True, append_images=[Image.new("RGB", (4, 4), "blue")])
    with pytest.raises(MediaPreparationError, match="image_dimensions_or_animation"):
        ManualUpload(stream.getvalue(), ".png").prepare()


def test_fit_adds_padding_and_does_not_crop_or_stretch():
    artwork = Image.new("RGB", (60, 30), "red")
    artwork.paste("lime", (0, 0, 12, 30))
    artwork.paste("blue", (48, 0, 60, 30))
    stream = io.BytesIO()
    artwork.save(stream, format="PNG")
    result = ManualUpload(stream.getvalue(), ".png", normalize_4x5=True).prepare()
    with Image.open(io.BytesIO(result)) as decoded:
        assert decoded.size == (1080, 1350)
        assert decoded.getpixel((1, 675)) == (0, 255, 0)
        assert decoded.getpixel((1078, 675)) == (0, 0, 255)
        assert decoded.getpixel((540, 0)) == (8, 21, 37)
        assert decoded.getpixel((540, 405)) == (255, 0, 0)
        assert decoded.getpixel((540, 944)) == (255, 0, 0)


@pytest.mark.parametrize("filename", [
    "../private.png", r"..\private.png", "https://example.invalid/a.png",
    r"\\server\share\a.png", r"C:relative.png", "a.png:alternate", "CON.png",
])
def test_rejects_unsafe_local_paths(filename):
    with pytest.raises(MediaPreparationError, match="unsafe_file_path"):
        read_local_file(filename, root=Path.cwd(), limit=10)


def test_local_file_reader_and_limit(local_dir):
    artwork = local_dir / "input.png"
    artwork.write_bytes(b"synthetic")
    assert read_local_file(str(artwork), root=local_dir, limit=9) == b"synthetic"
    with pytest.raises(MediaPreparationError, match="file_too_large"):
        read_local_file(str(artwork), root=local_dir, limit=8)


def draft(**changes):
    values = {
        "content_id": "comic", "edition": "1", "title": "Vision Sport", "message": "Matchday story ⚽",
        "scheduled_at": NOW, "media_source": ManualUpload(sample(), ".png"),
    } | changes
    return build_draft(**values)


def test_new_editions_and_changed_content_invalidate_previous_approval():
    original = draft()
    approval = ApprovalRecord("editorial-1", original.draft.fingerprint, "editor", NOW, NOW + timedelta(hours=1))
    original_request = make_request(original.draft, original.image, approval_reference="editorial-1")
    assert _valid_approval(approval, original_request, original.draft.fingerprint, NOW)
    for changed in (
        draft(edition="2"), draft(message="Edited score"),
        draft(media_source=ManualUpload(sample(color="blue"), ".png")),
    ):
        assert changed.draft.fingerprint != original.draft.fingerprint
        request = make_request(changed.draft, changed.image, approval_reference="editorial-1")
        assert not _valid_approval(approval, request, changed.draft.fingerprint, NOW)
    assert draft(edition="2").draft.publication_key != original.draft.publication_key


def test_cli_offline_custom_jpeg_creates_complete_exact_preview(monkeypatch, local_dir):
    artwork, message = local_dir / "artwork.jpeg", local_dir / "copy.txt"
    artwork.write_bytes(sample("JPEG"))
    text = "Final score ⚽\n"
    message.write_bytes(text.encode("utf-8"))
    (local_dir / "banner.png").write_bytes(b"stale")
    monkeypatch.setattr(preparation, "PREVIEW_DIR", local_dir)
    monkeypatch.setattr(preparation.SupabaseConfig, "from_env", lambda: pytest.fail("No network in preview."))
    monkeypatch.setattr(sys, "argv", [
        "publication_preparation", "--content-id", "comic", "--edition", "2", "--title", "Matchday",
        "--message-file", str(message), "--image-file", str(artwork), "--scheduled-at", NOW.isoformat(), "--preview-only",
    ])
    assert preparation.main() == 0
    metadata = json.loads((local_dir / "preview.json").read_bytes())
    final = (local_dir / "banner.jpg").read_bytes()
    assert not (local_dir / "banner.png").exists()
    assert metadata["image_filename"] == "banner.jpg"
    assert metadata["image_mime_type"] == "image/jpeg"
    assert metadata["image_size_bytes"] == len(final)
    assert metadata["image_width"] == 32 and metadata["image_height"] == 16
    assert metadata["image_sha256"] == hashlib.sha256(final).hexdigest()
    assert (local_dir / "message.txt").read_bytes() == text.encode()
    rebuilt = draft(edition="2", title="Matchday", message=text, media_source=ManualUpload(artwork.read_bytes(), ".jpeg"))
    assert metadata["fingerprint"] == rebuilt.draft.fingerprint


def test_legacy_template_remains_unchanged_and_edition_one_is_reserved(monkeypatch, local_dir):
    monkeypatch.setattr(preparation, "PREVIEW_DIR", local_dir)
    monkeypatch.delenv("PUBLICATION_EDITION", raising=False)
    monkeypatch.delenv("PUBLICATION_SCHEDULE_UTC", raising=False)
    monkeypatch.setattr(sys, "argv", ["publication_preparation", "--preview-only"])
    assert preparation.main() == 0
    assert (local_dir / "banner.png").read_bytes() == TemplateGenerated().prepare()
    assert json.loads((local_dir / "preview.json").read_bytes())["edition"] == "1"
    with pytest.raises(SupabaseError, match="launch_edition_reserved"):
        draft(content_id="vision-sport-launch")


def test_failed_manual_image_does_not_fall_back_or_expose_path(monkeypatch, local_dir, capsys):
    file = local_dir / "secret-marker.png"
    file.write_bytes(b"corrupt")
    monkeypatch.setattr(preparation, "PREVIEW_DIR", local_dir)
    monkeypatch.setattr(preparation.TemplateGenerated, "prepare", lambda _: pytest.fail("Unexpected fallback"))
    monkeypatch.setattr(sys, "argv", [
        "publication_preparation", "--image-file", str(file), "--edition", "2",
        "--scheduled-at", NOW.isoformat(), "--preview-only",
    ])
    assert preparation.main() == 1
    assert not (local_dir / "banner.png").exists()
    assert "secret-marker" not in capsys.readouterr().out


def test_persistent_cli_fails_closed_without_supabase(monkeypatch, capsys):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.setenv("SUPABASE_SECRET_KEY", "sb_secret_synthetic")
    monkeypatch.setattr(sys, "argv", [
        "publication_preparation", "--edition", "1", "--scheduled-at", NOW.isoformat(),
    ])
    assert preparation.main() == 1
    assert "sb_secret_synthetic" not in capsys.readouterr().out


def test_all_marketing_categories_support_manual_artwork_and_bind_fingerprint():
    from config.marketing import CampaignCategory

    baseline = draft()
    categorized = [draft(campaign_category=category) for category in CampaignCategory]
    assert len(categorized) == 13
    assert {item.draft.publication_key for item in categorized} == {baseline.draft.publication_key}
    assert len({item.draft.fingerprint for item in categorized} | {baseline.draft.fingerprint}) == 14


def test_corporate_and_launch_templates_are_selectable():
    corporate = TemplateGenerated("corporate").prepare()
    assert corporate == TemplateGenerated("corporate").prepare()
    assert corporate != TemplateGenerated("launch").prepare()
    with Image.open(io.BytesIO(corporate)) as image:
        assert image.size == (1080, 1350)


def test_cli_accepts_categorized_text_only_campaign(monkeypatch, local_dir):
    copy = local_dir / "copy.txt"
    copy.write_text("Join our team of stadium reporters.", encoding="utf-8")
    monkeypatch.setattr(preparation, "PREVIEW_DIR", local_dir)
    monkeypatch.setattr(sys, "argv", [
        "publication_preparation", "--content-id", "recruitment", "--edition", "1",
        "--category", "global-recruitment", "--message-file", str(copy), "--text-only",
        "--title", "Reporter recruitment", "--scheduled-at", NOW.isoformat(), "--preview-only",
    ])
    assert preparation.main() == 0
    metadata = json.loads((local_dir / "preview.json").read_bytes())
    assert metadata["campaign_category"] == "global-recruitment"
    assert metadata["image_filename"] is None
