"""Local and generated image sources for publication preparation."""

import io
import stat
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PureWindowsPath
from typing import ClassVar, Protocol

from PIL import Image, ImageOps

from agents.facebook_publisher import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS
from brand.corporate_banner import render_corporate_banner
from brand.launch_banner import NAVY, SIZE, render_banner

TEMPLATES = {"launch": render_banner, "corporate": render_corporate_banner}
EXTENSIONS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG"}


class MediaSourceMode(StrEnum):
    MANUAL_UPLOAD = "manual_upload"
    TEMPLATE_GENERATED = "template_generated"
    AI_GENERATED = "ai_generated"


class MediaPreparationError(ValueError):
    """Fixed validation code safe for UI and CLI diagnostics."""


class MediaSource(Protocol):
    mode: ClassVar[MediaSourceMode]

    def prepare(self) -> bytes: ...


def read_local_file(filename: str, *, root: Path, limit: int) -> bytes:
    """Read a regular, nonlinked file under the trusted local working directory."""
    windows = PureWindowsPath(filename)
    candidate = Path(filename)
    if (
        not filename or "\x00" in filename or "://" in filename or filename.startswith(("\\", "//"))
        or ".." in windows.parts or ".." in candidate.parts
        or (windows.drive and not windows.is_absolute())
        or (windows.is_absolute() and not candidate.is_absolute())
        or any(":" in part or PureWindowsPath(part).is_reserved() for part in windows.parts if part != windows.anchor)
    ):
        raise MediaPreparationError("unsafe_file_path")
    try:
        root = root.resolve(strict=True)
        target = candidate if candidate.is_absolute() else root / candidate
        if not target.is_relative_to(root) or not target.resolve(strict=False).is_relative_to(root):
            raise MediaPreparationError("unsafe_file_path")
        current = root
        for part in target.relative_to(root).parts:
            current /= part
            if current.is_symlink() or current.is_junction():
                raise MediaPreparationError("unsafe_file_path")
        if not stat.S_ISREG(target.stat().st_mode):
            raise MediaPreparationError("unsafe_file_path")
        with target.open("rb") as file:
            data = file.read(limit + 1)
    except OSError:
        raise MediaPreparationError("file_unavailable") from None
    if len(data) > limit:
        raise MediaPreparationError("file_too_large")
    return data


@dataclass(frozen=True)
class ManualUpload:
    """An uploaded byte stream plus a filename extension, independent of transport."""

    mode: ClassVar[MediaSourceMode] = MediaSourceMode.MANUAL_UPLOAD
    data: bytes = field(repr=False)
    extension: str
    normalize_4x5: bool = False

    def prepare(self) -> bytes:
        expected = EXTENSIONS.get(self.extension.lower())
        if expected is None:
            raise MediaPreparationError("unsupported_image_extension")
        if not self.data or len(self.data) > MAX_IMAGE_BYTES:
            raise MediaPreparationError("invalid_image_size")
        try:
            with Image.open(io.BytesIO(self.data)) as source:
                if source.format != expected:
                    raise MediaPreparationError("image_format_mismatch")
                if source.width * source.height > MAX_IMAGE_PIXELS or getattr(source, "is_animated", False):
                    raise MediaPreparationError("image_dimensions_or_animation")
                source.verify()
            with Image.open(io.BytesIO(self.data), formats=[expected]) as source:
                source.load()
                oriented = ImageOps.exif_transpose(source)
                has_alpha = expected == "PNG" and ("A" in oriented.getbands() or "transparency" in oriented.info)
                pixels = oriented.convert("RGBA" if has_alpha else "RGB")
                if self.normalize_4x5:
                    contained = ImageOps.contain(pixels, SIZE, method=Image.Resampling.LANCZOS)
                    clean = Image.new("RGB", SIZE, NAVY)
                    offset = ((SIZE[0] - contained.width) // 2, (SIZE[1] - contained.height) // 2)
                    clean.paste(contained, offset, contained.getchannel("A") if has_alpha else None)
                else:
                    clean = Image.new(pixels.mode, pixels.size)
                    clean.paste(pixels)
                output = io.BytesIO()
                if expected == "JPEG":
                    clean.save(output, format="JPEG", quality=95, subsampling=0)
                else:
                    clean.save(output, format="PNG")
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            if isinstance(exc, MediaPreparationError):
                raise
            raise MediaPreparationError("invalid_image") from None
        result = output.getvalue()
        if len(result) > MAX_IMAGE_BYTES:
            raise MediaPreparationError("normalized_image_too_large")
        return result


@dataclass(frozen=True)
class TemplateGenerated:
    mode: ClassVar[MediaSourceMode] = MediaSourceMode.TEMPLATE_GENERATED
    template: str = "launch"

    def prepare(self) -> bytes:
        renderer = TEMPLATES.get(self.template)
        if renderer is None:
            raise MediaPreparationError("unknown_template")
        return renderer()
