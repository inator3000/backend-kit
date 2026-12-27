"""What an uploaded file really is, judged by its bytes; photo thumbnails,
viewer previews and portrait squares that fit a small container.

Needs the ``photos`` extra (Pillow). The client's ``Content-Type`` and file
name are never trusted: a photo is whatever Pillow decodes among
:data:`PHOTO_FORMATS`, a PDF is a PDF by its signature, a text document UTF-8
without NUL bytes that is not markup. Everything else (HTML, SVG, archives,
executables) is for the application to refuse, so nothing it hands back can
run in a browser.

Decoding is held to a memory budget for a 1 GiB container:

- one decode at a time in the whole process, on one thread kept for it and
  shared by every :class:`PhotoDecoder`. The caller's thread waits. The
  thread matters as much as the turn: glibc gives each thread its own heap
  and keeps what was freed there, so decodes that took turns on the callers'
  threads still left one picture's memory behind per thread. Bodies queued
  for their turn still count toward memory;
- a per-format pixel budget (:data:`MAX_DECODED_PIXELS`): a 40 MP RGBA PNG
  peaks at ~400 MiB; Pillow's WebP and AVIF decoders hold several RGBA
  copies, so they get 16 MP (~330 MiB);
- a baseline JPEG decodes at 1/2 to 1/8 scale (``draft``), so the budget
  applies to that reduced size and a camera's 50-89 MP JPEG fits. A JPEG
  whose first scan carries fewer components than the frame (progressive, or
  one scan per component) makes libjpeg buffer every coefficient at full
  size before it scales, so it is held to the budget on its declared size
  (40 MP: at most ~320 MiB, even CMYK 4:4:4). That check runs before anything
  decodes: a PNG's ``getexif()`` may load the whole image;
- lossless and hierarchical JPEG frames are refused: libjpeg-turbo ignores
  the DCT scale in lossless mode and writes full-width rows into the buffer
  ``draft`` shrank (heap corruption before Pillow 13, an ``OSError`` since);
- a JPEG with an MP index (a camera's preview frame, Pillow's ``MPO``) is a
  JPEG, read at its first frame;
- no full-size copy is ever made: the image is reduced in place and turned
  upright after it is small. The variants carry no metadata (no EXIF, no
  GPS); the original is the application's to keep byte for byte.

Pillow's own bomb threshold (89 MP declared) refuses larger files before
decoding. Extracted from familyinator3000's ``media/decode.py`` (preview,
portrait) and thinginator3000 / cookinator3000's ``media.py``.
"""

from __future__ import annotations

import contextvars
import functools
import hashlib
import logging
import math
import os
import struct
import unicodedata
import warnings
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from typing import Generic, ParamSpec, TypeVar

from PIL import ExifTags, Image, UnidentifiedImageError

P = ParamSpec("P")
R = TypeVar("R")
T = TypeVar("T")

LOGGER = logging.getLogger("inator_backend_kit.photos")

# Pillow format name -> the media type the file is served with. HEIC is not
# here: Pillow (13 included) has no HEIF decoder (phones convert to JPEG on
# upload).
PHOTO_FORMATS: Mapping[str, str] = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
    "AVIF": "image/avif",
}
PHOTO_TYPES = frozenset(PHOTO_FORMATS.values())
# The most pixels an image is decoded at, per format (see the module notes).
MAX_DECODED_PIXELS: Mapping[str, int] = {
    "JPEG": 40_000_000,
    "PNG": 40_000_000,
    "WEBP": 16_000_000,
    "AVIF": 16_000_000,
}
# Thumbnails, previews and portraits are WebP.
VARIANT_TYPE = "image/webp"
PDF_TYPE = "application/pdf"
TEXT_TYPE = "text/plain; charset=utf-8"
EXTENSIONS: Mapping[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/avif": ".avif",
    PDF_TYPE: ".pdf",
    TEXT_TYPE: ".txt",
}

# What Pillow raises for bytes it cannot read: a damaged EXIF block raises
# TypeError or struct.error, a damaged AVIF RuntimeError, a cut file EOFError.
# Those are also what a bug raises (an application's ``read_exif`` included),
# so a refusal made of one is logged with its type.
_UNEXPECTED_DECODE_ERRORS = (
    TypeError,
    RuntimeError,
    EOFError,
    IndexError,
    KeyError,
    struct.error,
)
_DECODE_ERRORS = (
    OSError,
    ValueError,
    SyntaxError,
    *_UNEXPECTED_DECODE_ERRORS,
    Image.DecompressionBombError,
)
_STANDALONE_MARKERS = {0x01, *range(0xD0, 0xD9)}  # TEM, RSTn, SOI: no length
_FRAME_MARKERS = set(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}  # SOFn (not DHT, JPG, DAC)
# Baseline, extended and progressive frames (Huffman or arithmetic).
_DECODABLE_FRAMES = {0xC0, 0xC1, 0xC2, 0xC9, 0xCA}
# EXIF orientation -> the stored-image point (x, y) of the upright point
# (u, v), for a stored image ``w`` x ``h`` (the inverse of exif_transpose).
_UPRIGHT_TO_STORED = {
    1: lambda u, v, w, h: (u, v),
    2: lambda u, v, w, h: (w - u, v),
    3: lambda u, v, w, h: (w - u, h - v),
    4: lambda u, v, w, h: (u, h - v),
    5: lambda u, v, w, h: (v, u),
    6: lambda u, v, w, h: (v, h - u),
    7: lambda u, v, w, h: (w - v, h - u),
    8: lambda u, v, w, h: (w - v, u),
}
_TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


def _new_decode_thread() -> ThreadPoolExecutor:
    return ThreadPoolExecutor(max_workers=1, thread_name_prefix="photo-decode")


_decode_thread = _new_decode_thread()


def _renew_decode_thread() -> None:
    global _decode_thread
    _decode_thread = _new_decode_thread()


if hasattr(os, "register_at_fork"):
    # A forked child has the executor but not its thread, and would wait for
    # it forever.
    os.register_at_fork(after_in_child=_renew_decode_thread)


def _on_the_decode_thread(work: Callable[P, R]) -> Callable[P, R]:
    """Run ``work`` on the process's one decode thread, in the caller's
    context, and wait for it. What it raises goes to the caller. ``work``
    must not decode again from inside (a ``read_exif`` or ``fit`` that does
    waits for itself)."""

    @functools.wraps(work)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        context = contextvars.copy_context()
        return _decode_thread.submit(context.run, work, *args, **kwargs).result()

    return run


@dataclass(frozen=True)
class DecodedPhoto(Generic[T]):
    """A decoded photo: its type by its bytes, its upright size (the declared
    size, turned for EXIF orientations 5-8), its WebP thumbnail, its WebP
    preview (``None`` without a ``preview_edge``) and what ``read_exif``
    returned (``None`` without one)."""

    content_type: str
    width: int
    height: int
    thumbnail: bytes
    preview: bytes | None = None
    exif: T | None = None


@dataclass(frozen=True)
class Crop:
    """A rectangle in fractions of the upright image."""

    x: float
    y: float
    w: float
    h: float


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_pdf(data: bytes) -> bool:
    """A PDF by its signature."""

    return data.startswith(b"%PDF-")


def is_plain_text(data: bytes) -> bool:
    """UTF-8 text without NUL bytes that is not markup (HTML, SVG, XML)."""

    if not data or b"\x00" in data:
        return False
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return not text.lstrip("﻿ \t\r\n").startswith("<")


def strip_control_characters(name: str) -> str:
    """``name`` without C0 control characters and DEL."""

    return "".join(char for char in name if not (char < " " or char == "\x7f"))


def clean_name(
    raw: str | None,
    fallback: str,
    *,
    tidy: Callable[[str], str] = strip_control_characters,
) -> str:
    """An uploaded file's name as display metadata: its last path segment,
    ``tidy`` applied (by default: control characters removed), NFC, at most
    200 characters; ``fallback`` when nothing is left."""

    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = unicodedata.normalize("NFC", tidy(name)).strip()
    return name[:200] or fallback


def download_name(name: str, content_type: str) -> str:
    """``name`` with the extension its content type has, unless it has it already."""

    extension = EXTENSIONS.get(content_type, "")
    lower = name.lower()
    if not extension or lower.endswith(extension):
        return name
    if extension == ".jpg" and lower.endswith(".jpeg"):
        return name
    return f"{name}{extension}"


def jpeg_layout(data: bytes) -> tuple[int | None, int | None]:
    """A JPEG's frame marker (SOFn) and how many components its first scan
    (SOS) carries; ``None`` for what cannot be read. Segments are skipped by
    their lengths, so the markers of an EXIF thumbnail inside APP1 are never
    mistaken for the image's."""

    frame = None
    position = 2  # after SOI
    while position + 4 <= len(data):
        if data[position] != 0xFF:
            return frame, None
        marker = data[position + 1]
        if marker == 0xFF:  # fill byte
            position += 1
            continue
        if marker in _STANDALONE_MARKERS:
            position += 2
            continue
        if marker in _FRAME_MARKERS and frame is None:
            frame = marker
        if marker == 0xDA:
            return frame, data[position + 4] if position + 4 < len(data) else None
        position += 2 + int.from_bytes(data[position + 2 : position + 4], "big")
    return frame, None


def _orientation(image: Image.Image) -> int:
    return image.getexif().get(ExifTags.Base.Orientation, 1)


def _webp(image: Image.Image, quality: int) -> bytes:
    has_alpha = image.mode in {"RGBA", "LA", "PA"} or (
        image.mode == "P" and "transparency" in image.info
    )
    out = BytesIO()
    image.convert("RGBA" if has_alpha else "RGB").save(
        out, "WEBP", quality=quality, method=4
    )
    return out.getvalue()


class PhotoDecoder:
    """Photo decoding with one application's sizes and refusal.

    ``refuse`` builds the exception for anything that is not a photo this
    decoder takes (the application's 422, e.g. ``file.unsupported_type``).
    ``thumbnail_edge`` and ``preview_edge`` bound the variants ``decode``
    makes; without a preview the photo is decoded at twice the thumbnail
    edge. ``portrait_edge`` is the side of ``portrait`` squares.
    ``max_decoded_pixels`` is copied into the mutable
    :attr:`max_decoded_pixels`, which every call reads.
    """

    def __init__(
        self,
        *,
        refuse: Callable[[], Exception],
        thumbnail_edge: int = 480,
        preview_edge: int | None = None,
        portrait_edge: int = 256,
        thumbnail_quality: int = 80,
        preview_quality: int = 82,
        portrait_quality: int = 85,
        max_decoded_pixels: Mapping[str, int] = MAX_DECODED_PIXELS,
    ) -> None:
        if set(max_decoded_pixels) != set(PHOTO_FORMATS):
            raise ValueError("max_decoded_pixels needs a budget for every photo format")
        self.refuse = refuse
        self.thumbnail_edge = thumbnail_edge
        self.preview_edge = preview_edge
        self.portrait_edge = portrait_edge
        self.thumbnail_quality = thumbnail_quality
        self.preview_quality = preview_quality
        self.portrait_quality = portrait_quality
        self.max_decoded_pixels: dict[str, int] = dict(max_decoded_pixels)

    def open(self, data: bytes) -> tuple[Image.Image, str]:
        """The image (not decoded yet) and its format; refused when it is not
        one of :data:`PHOTO_FORMATS` or a JPEG frame this decoder can scale.
        The caller closes the image."""

        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            try:
                image = Image.open(BytesIO(data), formats=list(PHOTO_FORMATS))
            except (
                UnidentifiedImageError,
                Image.DecompressionBombWarning,
                *_DECODE_ERRORS,
            ) as error:
                raise self._refusal(error) from error
        image_format = "JPEG" if image.format == "MPO" else (image.format or "")
        if image_format not in PHOTO_FORMATS:
            image.close()
            raise self.refuse()
        if image_format == "JPEG" and jpeg_layout(data)[0] not in _DECODABLE_FRAMES:
            image.close()
            raise self.refuse()
        return image, image_format

    def _refusal(self, error: BaseException) -> Exception:
        if isinstance(error, _UNEXPECTED_DECODE_ERRORS):
            # The type only: the message may quote the file.
            LOGGER.warning("Photo refused after %s while decoding", type(error).__name__)
        return self.refuse()

    def photo_type(self, data: bytes) -> str | None:
        """The served type when ``data`` opens as a photo this decoder takes,
        else ``None``; nothing is decoded."""

        try:
            image, image_format = self.open(data)
        except Exception:
            return None
        image.close()
        return PHOTO_FORMATS[image_format]

    def verified_type(self, data: bytes) -> str | None:
        """Like :meth:`photo_type`, with Pillow's ``verify()`` over the file
        (refused when it fails): for a photo stored as a document, without
        variants."""

        try:
            image, image_format = self.open(data)
        except Exception:
            return None
        try:
            image.verify()
        except Exception as error:
            raise self.refuse() from error
        finally:
            image.close()
        return PHOTO_FORMATS[image_format]

    def _check_budget(self, image: Image.Image, image_format: str, data: bytes) -> None:
        """Refuse a JPEG that buffers every coefficient at full size above
        the budget, before anything decodes."""

        first_scan = jpeg_layout(data)[1] if image_format == "JPEG" else None
        whole = image_format == "JPEG" and (
            image.info.get("progressive")
            or first_scan is None
            or first_scan < image.layers
        )
        if whole and image.width * image.height > self.max_decoded_pixels[image_format]:
            raise self.refuse()

    @_on_the_decode_thread
    def decode(
        self, data: bytes, *, read_exif: Callable[[Image.Exif], T] | None = None
    ) -> DecodedPhoto[T]:
        """Decode a photo at the largest variant's scale, turn it upright and
        make its preview (with a ``preview_edge``) and its thumbnail.

        ``read_exif`` gets the EXIF the decode has already parsed (e.g. to
        read a GPS position) and its result is :attr:`DecodedPhoto.exif`.
        """

        edge = self.preview_edge or self.thumbnail_edge
        draft_edge = max(self.preview_edge or 0, self.thumbnail_edge * 2)
        image, image_format = self.open(data)
        try:
            limit = self.max_decoded_pixels[image_format]
            width, height = image.size
            self._check_budget(image, image_format, data)
            image.draft("RGB", (draft_edge, draft_edge))
            if image.width * image.height > limit:
                raise self.refuse()
            orientation = _orientation(image)
            if orientation in {5, 6, 7, 8}:
                width, height = height, width
            exif = read_exif(image.getexif()) if read_exif is not None else None
            image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            # Turned by the orientation alone, as ``portrait`` does:
            # ``ImageOps.exif_transpose`` writes the whole EXIF block
            # back and fails on a damaged one the photo itself survives.
            method = _TRANSPOSE.get(orientation)
            upright = image.transpose(method) if method is not None else image
            preview = None
            if self.preview_edge is not None:
                preview = _webp(upright, self.preview_quality)
                upright.thumbnail(
                    (self.thumbnail_edge, self.thumbnail_edge),
                    Image.Resampling.LANCZOS,
                )
            thumbnail = _webp(upright, self.thumbnail_quality)
        except _DECODE_ERRORS as error:
            raise self._refusal(error) from error
        finally:
            image.close()
        return DecodedPhoto(
            PHOTO_FORMATS[image_format], width, height, thumbnail, preview, exif
        )

    def _portrait_reduction(self, pixels: int, side: float, image_format: str) -> int:
        """The JPEG scale (1, 2, 4 or 8) to decode a portrait at: the smallest
        that fits the format's budget, else the largest that still gives the
        crop ``portrait_edge`` pixels. A small face in a 50-89 MP camera JPEG
        is decoded at half size and comes out a little softer instead of
        being refused."""

        budget = 1
        while budget < 8 and pixels / (budget * budget) > self.max_decoded_pixels[image_format]:
            budget *= 2
        quality = 1
        while quality < 8 and side / (quality * 2) >= self.portrait_edge:
            quality *= 2
        return max(budget, quality)

    @_on_the_decode_thread
    def portrait(
        self,
        data: bytes,
        crop: Crop,
        *,
        fit: Callable[[Crop, int, int], Crop] | None = None,
    ) -> bytes:
        """A square portrait (``portrait_edge`` WebP, no metadata) from
        ``crop`` of the upright image, decoded at the smallest scale that
        still gives the crop that many pixels (within the same budget as
        :meth:`decode`). ``fit(crop, width, height)`` gets the upright size
        once it is known, inside the budget, and returns the crop to cut
        (e.g. made square in pixels); what it raises goes to the caller."""

        # An infinite side made every coordinate infinite and round() raised
        # OverflowError out of the call instead of the refusal.
        if not all(math.isfinite(side) for side in (crop.x, crop.y, crop.w, crop.h)):
            raise self.refuse()
        image, image_format = self.open(data)
        try:
            limit = self.max_decoded_pixels[image_format]
            self._check_budget(image, image_format, data)
            # Only a JPEG decodes at a reduced scale; any other format is
            # held to the budget on its declared size before the EXIF is
            # read, since a PNG's getexif() decodes every pixel.
            if image_format != "JPEG" and image.width * image.height > limit:
                raise self.refuse()
            orientation = _orientation(image)
            stored_w, stored_h = image.size
            turned = orientation in {5, 6, 7, 8}
            upright_w = stored_h if turned else stored_w
            if fit is not None:
                crop = fit(crop, upright_w, stored_w if turned else stored_h)
            side = max(1.0, crop.w * upright_w)
            reduction = self._portrait_reduction(stored_w * stored_h, side, image_format)
            if reduction > 1:
                image.draft(
                    "RGB",
                    (math.ceil(stored_w / reduction), math.ceil(stored_h / reduction)),
                )
            if image.width * image.height > limit:
                raise self.refuse()
            w, h = image.size
            uw, uh = (h, w) if turned else (w, h)
            box = (
                crop.x * uw,
                crop.y * uh,
                (crop.x + crop.w) * uw,
                (crop.y + crop.h) * uh,
            )
            mapping = _UPRIGHT_TO_STORED.get(orientation, _UPRIGHT_TO_STORED[1])
            corners = [
                mapping(u, v, w, h) for u in (box[0], box[2]) for v in (box[1], box[3])
            ]
            stored_box = (
                max(0, round(min(x for x, _ in corners))),
                max(0, round(min(y for _, y in corners))),
                min(w, round(max(x for x, _ in corners))),
                min(h, round(max(y for _, y in corners))),
            )
            if stored_box[2] <= stored_box[0] or stored_box[3] <= stored_box[1]:
                raise self.refuse()
            piece = image.crop(stored_box)
            method = _TRANSPOSE.get(orientation)
            if method is not None:
                piece = piece.transpose(method)
            square = piece.resize(
                (self.portrait_edge, self.portrait_edge), Image.Resampling.LANCZOS
            )
            return _webp(square, self.portrait_quality)
        except _DECODE_ERRORS as error:
            raise self._refusal(error) from error
        finally:
            image.close()


__all__ = [
    "EXTENSIONS",
    "MAX_DECODED_PIXELS",
    "PDF_TYPE",
    "PHOTO_FORMATS",
    "PHOTO_TYPES",
    "TEXT_TYPE",
    "VARIANT_TYPE",
    "Crop",
    "DecodedPhoto",
    "PhotoDecoder",
    "clean_name",
    "download_name",
    "is_pdf",
    "is_plain_text",
    "jpeg_layout",
    "sha256",
    "strip_control_characters",
]
