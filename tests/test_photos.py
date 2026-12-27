"""Photo decoding within a memory budget: what is refused before it decodes,
what is decoded at a reduced scale, upright variants without metadata.

The hostile JPEGs are hand-built (Pillow cannot write them); the set comes
from thinginator3000, cookinator3000 and familyinator3000, whose copies of
this decoder the kit replaces.
"""

from __future__ import annotations

import contextvars
import os
import subprocess
import sys
import textwrap
import threading
from io import BytesIO

import pytest
from PIL import Image, ImageOps

from inator_backend_kit import photos
from inator_backend_kit.photos import Crop, PhotoDecoder


class Refused(Exception):
    pass


def _decoder(**options) -> PhotoDecoder:
    return PhotoDecoder(refuse=Refused, **options)


THING = dict()  # thumbnail only (thinginator, cookinator)
FAMILY = dict(preview_edge=1600)  # thumbnail and viewer preview (familyinator)


def image_bytes(
    color: str = "orange",
    size: tuple[int, int] = (64, 48),
    fmt: str = "PNG",
    *,
    exif_orientation: int | None = None,
    gps: bool = False,
) -> bytes:
    image = Image.new("RGB", size, color)
    out = BytesIO()
    exif = Image.Exif()
    if exif_orientation is not None:
        exif[0x0112] = exif_orientation
    if gps:
        exif[0x8825] = {1: "N", 2: (50.0, 27.0, 0.0)}
    image.save(out, fmt, exif=exif) if len(exif) else image.save(out, fmt)
    return out.getvalue()


def two_halves(size=(400, 300), fmt="PNG", exif_orientation: int | None = None) -> bytes:
    """Red on the left half, blue on the right (as stored)."""

    image = Image.new("RGB", size, "red")
    image.paste(Image.new("RGB", (size[0] // 2, size[1]), "blue"), (size[0] // 2, 0))
    out = BytesIO()
    if exif_orientation is not None:
        exif = Image.Exif()
        exif[0x0112] = exif_orientation
        image.save(out, fmt, exif=exif)
    else:
        image.save(out, fmt)
    return out.getvalue()


def _segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload


def multiscan_jpeg(width: int, height: int) -> bytes:
    """A valid baseline (SOF0) grey JPEG with one scan per component, which
    Pillow cannot write: three components at 1x1 sampling, all-ones
    quantisation, one-symbol Huffman tables. Every 8x8 block of value 128 is
    DC difference 0 then end-of-block: the bits ``00``."""

    one_symbol = bytes([1] + [0] * 15) + b"\x00"
    frame = bytes([8]) + height.to_bytes(2, "big") + width.to_bytes(2, "big") + bytes([3])
    frame += b"".join(bytes([component, 0x11, 0]) for component in (1, 2, 3))
    blocks = ((width + 7) // 8) * ((height + 7) // 8)
    bits = 2 * blocks
    scan_data = b"\x00" * (bits // 8) + (bytes([0xFF >> (bits % 8)]) if bits % 8 else b"")
    scans = b"".join(
        _segment(0xDA, bytes([1, component, 0x00, 0, 63, 0])) + scan_data
        for component in (1, 2, 3)
    )
    return (
        b"\xff\xd8"
        + _segment(0xDB, b"\x00" + bytes([1] * 64))
        + _segment(0xC0, frame)
        + _segment(0xC4, b"\x00" + one_symbol)
        + _segment(0xC4, b"\x10" + one_symbol)
        + scans
        + b"\xff\xd9"
    )


def lossless_jpeg(width: int, height: int) -> bytes:
    """A grey lossless (SOF3) JPEG: one component, predictor 1, every sample
    128 coded as difference 0 with a one-symbol table (one bit each)."""

    frame = bytes([8]) + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x01\x01\x11\x00"
    bits = width * height
    scan_data = b"\x00" * (bits // 8) + (bytes([0xFF >> (bits % 8)]) if bits % 8 else b"")
    return (
        b"\xff\xd8"
        + _segment(0xC3, frame)
        + _segment(0xC4, b"\x00" + bytes([1] + [0] * 15) + b"\x00")
        + _segment(0xDA, bytes([1, 1, 0x00, 1, 0, 0]))
        + scan_data
        + b"\xff\xd9"
    )


def mpo_bytes() -> bytes:
    """A JPEG carrying a second (preview) frame in an MP index, as cameras write."""

    out = BytesIO()
    Image.new("RGB", (1200, 900), "navy").save(
        out, "MPO", save_all=True, append_images=[Image.new("RGB", (640, 480), "gold")]
    )
    return out.getvalue()


def decoded(data: bytes) -> Image.Image:
    image = Image.open(BytesIO(data))
    image.load()
    return image


def _close(a, b, tolerance: int = 60) -> bool:
    return all(abs(x - y) <= tolerance for x, y in zip(a, b, strict=True))


# -- what is a photo ---------------------------------------------------------------


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP", "AVIF"])
def test_each_photo_format_decodes_to_webp_variants(fmt: str) -> None:
    made = _decoder(**FAMILY).decode(image_bytes(size=(2000, 1000), fmt=fmt))
    assert (made.content_type, made.width, made.height) == (photos.PHOTO_FORMATS[fmt], 2000, 1000)
    assert decoded(made.preview).format == "WEBP"
    assert decoded(made.preview).size == (1600, 800)
    assert decoded(made.thumbnail).size == (480, 240)


def test_without_a_preview_edge_only_the_thumbnail_is_made() -> None:
    made = _decoder(**THING).decode(image_bytes(size=(2000, 1000)))
    assert made.preview is None
    assert decoded(made.thumbnail).size == (480, 240)


@pytest.mark.parametrize(
    "data",
    [
        b"<svg xmlns='http://www.w3.org/2000/svg'/>",
        b"GIF89a\x01\x00\x01\x00\x00\x00\x00;",
        b"%PDF-1.4\n%%EOF\n",
        b"",
        b"\x89PNG\r\n\x1a\n broken",
    ],
)
def test_what_is_not_a_photo_is_refused(data: bytes) -> None:
    decoder = _decoder()
    with pytest.raises(Refused):
        decoder.decode(data)
    assert decoder.photo_type(data) is None


def test_a_jpeg_with_a_preview_frame_is_a_jpeg() -> None:
    """Cameras embed a preview image in an MP index: Pillow reads it as MPO."""

    decoder = _decoder()
    made = decoder.decode(mpo_bytes())
    assert (made.content_type, made.width, made.height) == ("image/jpeg", 1200, 900)
    assert decoder.photo_type(mpo_bytes()) == "image/jpeg"


def test_a_photo_stored_as_a_document_is_verified_not_decoded() -> None:
    decoder = _decoder()
    assert decoder.verified_type(image_bytes(fmt="WEBP")) == "image/webp"
    assert decoder.verified_type(b"plain text") is None
    truncated = image_bytes(size=(300, 300), fmt="PNG")[:-40]
    with pytest.raises(Refused):
        decoder.verified_type(truncated)


# -- decode budget ------------------------------------------------------------------


def test_photos_are_decoded_within_a_pixel_budget() -> None:
    """A PNG decodes whole and is held to the budget; a baseline JPEG decodes
    at a reduced scale, so the same size passes; a JPEG that buffers every
    coefficient (progressive, one scan per component) counts its declared
    size; a lossless JPEG is never decoded."""

    budget = {"JPEG": 8_000_000, "PNG": 4_000_000, "WEBP": 1_000_000, "AVIF": 1_000_000}
    decoder = _decoder(max_decoded_pixels=budget, **FAMILY)
    for data in (image_bytes(size=(2400, 1800)), image_bytes(size=(1200, 1000), fmt="WEBP")):
        with pytest.raises(Refused):
            decoder.decode(data)

    # 31 MP: decoded at 1/2 scale (3200 x 2400, 7.7 MP) for its preview.
    big = image_bytes(size=(6400, 4800), fmt="JPEG")
    made = decoder.decode(big)
    assert (made.width, made.height) == (6400, 4800)
    assert decoded(made.preview).size == (1600, 1200)
    assert decoded(made.thumbnail).size == (480, 360)

    # The same size buffered at full size (progressive, one scan per
    # component) is refused, by the decode and by the portrait.
    progressive = BytesIO()
    Image.new("RGB", (6400, 4800), "teal").save(progressive, "JPEG", progressive=True)
    for data in (progressive.getvalue(), multiscan_jpeg(6400, 4800)):
        with pytest.raises(Refused):
            decoder.decode(data)
        with pytest.raises(Refused):
            decoder.portrait(data, Crop(0, 0, 0.5, 0.5))
    decoder.decode(multiscan_jpeg(1600, 1200))

    with pytest.raises(Refused):
        decoder.decode(lossless_jpeg(64, 48))

    # A scan marker inside an APP segment (an EXIF thumbnail's) is not the image's.
    fake_scan = b"\xff\xe1\x00\x0aExif\xff\xda\x01\x01"
    decoder.decode(big[:2] + fake_scan + big[2:])


def test_the_budget_is_read_at_each_call() -> None:
    decoder = _decoder()
    data = image_bytes(size=(2400, 1800))
    decoder.decode(data)
    decoder.max_decoded_pixels["PNG"] = 4_000_000
    with pytest.raises(Refused):
        decoder.decode(data)
    assert photos.MAX_DECODED_PIXELS["PNG"] == 40_000_000


def test_a_budget_must_name_every_format() -> None:
    with pytest.raises(ValueError):
        _decoder(max_decoded_pixels={"JPEG": 1})


def test_a_decompression_bomb_is_refused_before_decoding() -> None:
    """A 1-bit PNG declaring 100 MP is a few kilobytes on the wire."""

    out = BytesIO()
    Image.new("1", (10_000, 10_000)).save(out, "PNG")
    assert len(out.getvalue()) < 100_000
    bomb = out.getvalue()
    decoder = _decoder()
    with pytest.raises(Refused):
        decoder.decode(bomb)
    assert decoder.photo_type(bomb) is None
    assert decoder.verified_type(bomb) is None


def test_lossless_and_hierarchical_frames_are_refused_before_decoding() -> None:
    decoder = _decoder()
    assert photos.jpeg_layout(lossless_jpeg(64, 48))[0] == 0xC3
    assert decoder.photo_type(lossless_jpeg(64, 48)) is None
    with pytest.raises(Refused):
        decoder.portrait(lossless_jpeg(64, 48), Crop(0, 0, 0.5, 0.5))


# -- upright, metadata ---------------------------------------------------------------


@pytest.mark.parametrize("orientation", range(1, 9))
def test_every_exif_orientation_is_turned_upright(orientation: int) -> None:
    """The variants and the portrait show the picture the way a viewer
    honouring the EXIF tag does; the size is the upright one."""

    decoder = _decoder(**FAMILY)
    data = two_halves((400, 300), "JPEG", exif_orientation=orientation)
    expected = ImageOps.exif_transpose(Image.open(BytesIO(data))).convert("RGB")
    made = decoder.decode(data)
    assert (made.width, made.height) == expected.size
    for variant in (made.thumbnail, made.preview):
        small = decoded(variant).convert("RGB")
        assert small.size == expected.size  # smaller than the edge: never enlarged
        for fx, fy in ((0.1, 0.1), (0.9, 0.9), (0.1, 0.9), (0.9, 0.1)):
            want = expected.getpixel((int(fx * expected.width), int(fy * expected.height)))
            got = small.getpixel((int(fx * small.width), int(fy * small.height)))
            assert _close(got, want), (orientation, fx, fy, got, want)

    side = expected.width / 3
    square = decoded(
        decoder.portrait(data, Crop(0, 0, 1 / 3, side / expected.height))
    ).convert("RGB")
    assert square.size == (256, 256)
    want = expected.getpixel((int(side / 2), int(side / 2)))
    assert _close(square.getpixel((128, 128)), want), (orientation, want)


def test_variants_carry_no_metadata_and_exif_reaches_the_reader() -> None:
    data = image_bytes(size=(800, 600), fmt="JPEG", exif_orientation=1, gps=True)
    seen = []

    def read_gps(exif: Image.Exif) -> object:
        seen.append(exif.get_ifd(0x8825).get(2))
        return "where"

    made = _decoder(**FAMILY).decode(data, read_exif=read_gps)
    assert made.exif == "where"
    assert seen == [(50.0, 27.0, 0.0)]
    for variant in (made.thumbnail, made.preview):
        image = decoded(variant)
        assert not image.getexif()
        assert "exif" not in image.info and "xmp" not in image.info
    assert _decoder().decode(data).exif is None


def test_a_transparent_photo_keeps_its_alpha() -> None:
    out = BytesIO()
    Image.new("RGBA", (64, 48), (0, 0, 0, 0)).save(out, "PNG")
    assert decoded(_decoder().decode(out.getvalue()).thumbnail).mode == "RGBA"


# -- portraits -------------------------------------------------------------------------


def test_a_portrait_is_a_square_of_the_crop() -> None:
    square = decoded(_decoder(portrait_edge=128).portrait(two_halves(), Crop(0.6, 0, 0.3, 0.4)))
    assert square.size == (128, 128)
    assert _close(square.convert("RGB").getpixel((64, 64)), (0, 0, 255))


def test_the_preview_is_decoded_at_its_own_scale() -> None:
    """A 5120 x 3840 JPEG decodes at 1/2 scale for a 1600 px preview (1/4
    would leave 1280 px); without a preview, at 1/4 for the thumbnail."""

    data = image_bytes(size=(5120, 3840), fmt="JPEG")
    made = _decoder(**FAMILY).decode(data)
    assert decoded(made.preview).size == (1600, 1200)
    assert decoded(made.thumbnail).size == (480, 360)
    assert decoded(_decoder(**THING).decode(data).thumbnail).size == (480, 360)


@pytest.mark.parametrize(
    "crop",
    [
        Crop(0, 0, float("inf"), 1),
        Crop(0, 0, 1, float("inf")),
        Crop(float("-inf"), 0, 0.5, 0.5),
        Crop(0, float("nan"), 0.5, 0.5),
        Crop(0, 0, float("nan"), 0.5),
    ],
)
def test_a_crop_that_is_not_a_finite_rectangle_is_refused(crop: Crop) -> None:
    with pytest.raises(Refused):
        _decoder().portrait(image_bytes(size=(400, 300)), crop)


def test_a_portrait_is_held_to_the_budget_of_formats_that_cannot_scale() -> None:
    data = image_bytes(size=(2400, 1800))  # a 4.3 MP PNG decodes whole
    budget = dict(photos.MAX_DECODED_PIXELS, PNG=4_000_000)
    with pytest.raises(Refused):
        _decoder(max_decoded_pixels=budget).portrait(data, Crop(0, 0, 0.25, 1 / 3))
    _decoder().portrait(data, Crop(0, 0, 0.25, 1 / 3))


_PEAK_MEMORY_TOOLS = textwrap.dedent(
    """
    import struct, sys, threading, zlib
    from inator_backend_kit import photos
    from inator_backend_kit.photos import Crop, PhotoDecoder

    def png(width, height):
        # A solid RGBA PNG written row by row: a small file, a big picture.
        def chunk(kind, data):
            crc = struct.pack(">I", zlib.crc32(kind + data))
            return struct.pack(">I", len(data)) + kind + data + crc
        packer = zlib.compressobj(9)
        row = b"\\x00" + b"\\x10\\x20\\x30\\xff" * width
        body = b"".join(packer.compress(row) for _ in range(height)) + packer.flush()
        header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
        return (b"\\x89PNG\\r\\n\\x1a\\n" + chunk(b"IHDR", header)
                + chunk(b"IDAT", body) + chunk(b"IEND", b""))

    class Refused(Exception):
        pass

    def peak_kib():
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])

    def reset_peak():
        # This process's own peak, reset here: ru_maxrss would also count
        # the peak of the pytest process it was forked from.
        try:
            with open("/proc/self/clear_refs", "w") as refs:
                refs.write("5")
        except OSError:
            print("unsupported")
            raise SystemExit(0)
        return peak_kib()
    """
)
_PEAK_MEMORY_OF_A_REFUSED_PORTRAIT = _PEAK_MEMORY_TOOLS + textwrap.dedent(
    """
    data = png(6000, 4000)  # 24 MP, 96 MiB as RGBA
    budget = dict(photos.MAX_DECODED_PIXELS, PNG=1_000_000)
    decoder = PhotoDecoder(refuse=Refused, max_decoded_pixels=budget)
    before = reset_peak()
    try:
        getattr(decoder, sys.argv[1])(data, *([Crop(0.4, 0.4, 0.2, 0.2)] if sys.argv[1] == "portrait" else []))
    except Refused:
        pass
    else:
        raise SystemExit("not refused")
    print((peak_kib() - before) // 1024)
    """
)


@pytest.mark.parametrize("call", ["decode", "portrait"])
def test_a_png_past_the_budget_is_refused_before_its_pixels_are_decoded(call: str) -> None:
    # Measured in a fresh process from a reset peak. Decoding the 24 MP PNG
    # would take about 96 MiB; refusing it first takes next to nothing.
    measured = subprocess.run(
        [sys.executable, "-c", _PEAK_MEMORY_OF_A_REFUSED_PORTRAIT, call],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert measured.returncode == 0, measured.stderr[-2000:]
    if measured.stdout.strip() == "unsupported":
        pytest.skip("needs Linux /proc/self/clear_refs to measure the peak")
    assert int(measured.stdout.strip()) < 32, f"peak grew by {measured.stdout.strip()} MiB"


def test_one_decode_runs_at_a_time_across_decoders() -> None:
    """Two decoders in two threads: the second decode waits until the first
    has finished (the memory budget is per process)."""

    inside = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def hold(_exif: Image.Exif) -> None:
        order.append("first in")
        inside.set()
        release.wait(5)
        order.append("first out")

    def note(_exif: Image.Exif) -> None:
        order.append("second in")

    data = image_bytes(fmt="JPEG")
    first = threading.Thread(target=lambda: _decoder().decode(data, read_exif=hold))
    second = threading.Thread(target=lambda: _decoder(**FAMILY).decode(data, read_exif=note))
    first.start()
    assert inside.wait(5)
    second.start()
    second.join(0.3)
    assert second.is_alive()
    release.set()
    first.join(5)
    second.join(5)
    assert order == ["first in", "first out", "second in"]


_PEAK_MEMORY_OF_MANY_CALLERS = _PEAK_MEMORY_TOOLS + textwrap.dedent(
    """
    decoder = PhotoDecoder(refuse=Refused)
    if sys.argv[1] == "provider_gif":  # a single sign-on provider's picture
        from io import BytesIO
        from PIL import Image
        from inator_backend_kit.oidc import pictures

        out = BytesIO()
        Image.new("P", (4000, 4000)).save(out, "GIF")
        data = out.getvalue()
        work = lambda: pictures._avatar(data)
    else:
        data = png(5000, 5000)  # 25 MP, 95 MiB as RGBA
        work = {
            "decode": lambda: decoder.decode(data),
            "portrait": lambda: decoder.portrait(data, Crop(0, 0, 1, 1)),
        }[sys.argv[1]]

    def grown_by(callers):
        before = reset_peak()
        done = []
        together = threading.Barrier(callers)

        def call():
            together.wait()
            work()
            done.append(1)
            # A server's worker threads live on after a request, and with
            # them what the allocator keeps for each.
            together.wait()

        threads = [threading.Thread(target=call) for _ in range(callers)]
        [thread.start() for thread in threads]
        [thread.join() for thread in threads]
        assert len(done) == callers
        return (peak_kib() - before) // 1024

    print(grown_by(int(sys.argv[2])))
    """
)


@pytest.mark.parametrize("call", ["decode", "portrait", "provider_gif"])
def test_photos_from_many_threads_take_the_memory_of_one(call: str) -> None:
    # An upload decodes on whichever worker thread serves it. Five small files
    # sent at once held five pictures' memory and stopped a 1 GiB container,
    # although they were decoded one after the other.
    def peak(callers: int) -> int:
        measured = subprocess.run(
            [sys.executable, "-c", _PEAK_MEMORY_OF_MANY_CALLERS, call, str(callers)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert measured.returncode == 0, measured.stderr[-2000:]
        if measured.stdout.strip() == "unsupported":
            pytest.skip("needs Linux /proc/self/clear_refs to measure the peak")
        return int(measured.stdout.strip())

    one, eight = peak(1), peak(8)
    assert eight < one * 1.5, f"one caller took {one} MiB, eight took {eight} MiB"


def test_photos_decode_in_a_forked_child() -> None:
    # A server that loads the application and then forks its workers.
    script = textwrap.dedent(
        """
        import os, signal, sys
        from io import BytesIO
        from PIL import Image
        from inator_backend_kit.photos import PhotoDecoder

        out = BytesIO()
        Image.new("RGB", (64, 48), "red").save(out, "PNG")
        decoder = PhotoDecoder(refuse=ValueError)
        decoder.decode(out.getvalue())
        child = os.fork()
        if child == 0:
            signal.alarm(20)
            os._exit(0 if decoder.decode(out.getvalue()).width == 64 else 1)
        sys.exit(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]))
        """
    )
    if not hasattr(os, "fork"):
        pytest.skip("needs fork")

    ran = subprocess.run(
        [sys.executable, "-W", "ignore::DeprecationWarning", "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert ran.returncode == 0, ran.stderr[-2000:]


def test_the_callbacks_see_the_callers_context() -> None:
    request = contextvars.ContextVar("request", default="none")
    request.set("upload-7")
    seen: list[str] = []

    def fit(crop: Crop, _width: int, _height: int) -> Crop:
        seen.append(request.get())
        return crop

    _decoder().decode(image_bytes(), read_exif=lambda _exif: seen.append(request.get()))
    _decoder().portrait(image_bytes(), Crop(0, 0, 0.5, 0.5), fit=fit)

    assert seen == ["upload-7", "upload-7"]


def test_a_small_face_in_a_big_camera_jpeg_still_makes_a_portrait() -> None:
    """A crop of 300 px would decode the whole photo at full size; over the
    budget it is decoded at half size instead of being refused."""

    budget = dict(photos.MAX_DECODED_PIXELS, JPEG=4_000_000)
    decoder = _decoder(max_decoded_pixels=budget)
    data = two_halves((4000, 3200), "JPEG")
    decoder.decode(data)
    square = decoded(decoder.portrait(data, Crop(0.1, 0.1, 0.075, 0.09375))).convert("RGB")
    assert square.size == (256, 256)
    assert _close(square.getpixel((128, 128)), (255, 0, 0))


def test_a_crop_outside_the_image_is_refused() -> None:
    with pytest.raises(Refused):
        _decoder().portrait(two_halves(), Crop(1.0, 1.0, 0.2, 0.2))


# -- names and types --------------------------------------------------------------------


def test_clean_name_keeps_the_last_segment_without_controls() -> None:
    assert photos.clean_name("C:\\Users\\a\\IMG\t1\n.jpg", "photo") == "IMG1.jpg"
    assert photos.clean_name("../../x/Cafe\u0301.png", "photo") == "Caf\u00e9.png"
    assert photos.clean_name("dir/", "photo") == "photo"
    assert photos.clean_name(None, "document") == "document"
    assert len(photos.clean_name("a" * 300, "x")) == 200
    spaced = photos.clean_name("a\nb.jpg", "x", tidy=lambda name: name.replace("\n", " "))
    assert spaced == "a b.jpg"


def test_download_name_adds_the_types_extension_once() -> None:
    assert photos.download_name("scan", photos.PDF_TYPE) == "scan.pdf"
    assert photos.download_name("IMG.JPEG", "image/jpeg") == "IMG.JPEG"
    assert photos.download_name("a.jpg", "image/jpeg") == "a.jpg"
    assert photos.download_name("notes", photos.TEXT_TYPE) == "notes.txt"
    assert photos.download_name("x", "application/zip") == "x"


@pytest.mark.parametrize(
    ("data", "text"),
    [
        (b"a list\n", True),
        ("\ufeffкнига".encode(), True),
        (b"  <html></html>", False),
        ("\ufeff<svg/>".encode(), False),
        (b"a\x00b", False),
        (b"\xff\xfe", False),
        (b"", False),
    ],
)
def test_plain_text_is_utf8_without_nul_or_markup(data: bytes, text: bool) -> None:
    assert photos.is_plain_text(data) is text


def test_pdf_and_sha256() -> None:
    assert photos.is_pdf(b"%PDF-1.7 ...") and not photos.is_pdf(b" %PDF-")
    assert photos.sha256(b"") == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def _orientated_with_gps(fmt: str, orientation: int, mode: str = "RGB") -> bytes:
    image = Image.new(mode, (64, 48))
    pixels = image.load()
    for x in range(64):
        for y in range(48):
            value = (x * 4 % 256, y * 5 % 256, (x + y) % 256, 255)
            pixels[x, y] = value[: len(mode)]
    exif = Image.Exif()
    exif[0x0112] = orientation
    exif[0x010F] = "cam"
    exif[0x8825] = {1: "N", 2: (1.0, 2.0, 3.0)}
    out = BytesIO()
    image.save(out, fmt, exif=exif.tobytes())
    return out.getvalue()


def _patched(data: bytes, offset: int, value: int) -> bytes:
    damaged = bytearray(data)
    damaged[offset] = value
    return bytes(damaged)


# One wrong byte in the EXIF block (the GPS directory's entry count) of a
# photo that has to be turned upright; one in an AVIF's
# item table. Each is the application's refusal or a photo, never a 500.
DAMAGED = {
    "jpeg-gps-count": (_orientated_with_gps("JPEG", 6), 81, 0xDC),
    "cmyk-jpeg-exif": (_orientated_with_gps("JPEG", 8, mode="CMYK"), 39, 0x45),
    "avif-item": (_orientated_with_gps("AVIF", 7), 316, 0xEC),
}


@pytest.mark.parametrize("name", sorted(DAMAGED))
def test_a_damaged_photo_is_refused_or_taken_never_an_error(name: str) -> None:
    data, offset, value = DAMAGED[name]
    damaged = _patched(data, offset, value)
    decoder = _decoder(preview_edge=1600)

    for call in (
        lambda: decoder.decode(damaged),
        lambda: decoder.portrait(damaged, Crop(0.1, 0.1, 0.5, 0.5)),
    ):
        try:
            call()
        except Refused:
            pass


def test_a_photo_with_damaged_exif_is_still_turned_upright() -> None:
    data, offset, value = DAMAGED["jpeg-gps-count"]

    decoded = _decoder().decode(_patched(data, offset, value))

    # Stored 64 x 48 with orientation 6: upright it is taller than wide.
    assert (decoded.width, decoded.height) == (48, 64)
    with Image.open(BytesIO(decoded.thumbnail)) as thumbnail:
        assert thumbnail.height > thumbnail.width


def test_a_refusal_made_of_an_unexpected_error_is_logged_with_its_type(caplog) -> None:
    data, offset, value = DAMAGED["avif-item"]

    with caplog.at_level("WARNING", logger="inator_backend_kit.photos"):
        with pytest.raises(Refused):
            _decoder().decode(_patched(data, offset, value))
        with pytest.raises(Refused):
            _decoder().decode(b"not a photo at all")

    # The damaged AVIF's RuntimeError is named; bytes that are no image are
    # an ordinary refusal and log nothing.
    assert [record.getMessage() for record in caplog.records] == [
        "Photo refused after RuntimeError while decoding"
    ]
