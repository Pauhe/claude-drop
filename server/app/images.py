"""Image normalisation. Pure functions over bytes — no I/O, no framework.

Everything Claude can actually read is decided here. Claude supports only
JPEG, PNG, GIF and WebP, so HEIC from an iPhone must be converted or it
arrives unreadable.
"""

from __future__ import annotations

import io
import re
import struct
import zlib
from dataclasses import dataclass

import pillow_heif
from PIL import Image, ImageOps

pillow_heif.register_heif_opener()

MAX_EDGE = 2000
# The API's own ceiling, which full_jpg may use but view variants may not.
MAX_API_EDGE = 8000
JPEG_QUALITY = 95
MAX_VARIANT_BYTES = 10 * 1024 * 1024

# An RGBA buffer at 40 Mpx is ~160 MB; the container is limited to 2 GB and
# allows two concurrent decodes. Resizing after decoding does not help — the
# allocation has already happened.
MAX_SOURCE_PIXELS = 40_000_000
Image.MAX_IMAGE_PIXELS = None  # we enforce our own limit explicitly

READABLE = {"image/jpeg", "image/png", "image/gif", "image/webp"}
LOSSLESS_FORMATS = {"PNG", "BMP", "TIFF"}

HEIF_BRANDS = {
    b"heic", b"heix", b"hevc", b"hevx", b"heim",
    b"heis", b"hevm", b"hevs", b"mif1", b"msf1",
}

_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
    (b"II*\x00", "image/tiff"),
    (b"MM\x00*", "image/tiff"),
    (b"%PDF-", "application/pdf"),
)


@dataclass(frozen=True)
class Variant:
    kind: str
    data: bytes
    width: int
    height: int


@dataclass(frozen=True)
class Normalised:
    kind: str
    media_type: str
    variants: list[Variant]
    width: int | None
    height: int | None
    error: str | None


def detect_media_type(data: bytes) -> str | None:
    """Identify a format from its bytes. There is no filename parameter on
    purpose: an extension is never evidence."""
    for magic, media_type in _MAGIC:
        if data[: len(magic)] == magic:
            return media_type
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp":
        # The major brand sits at 8:12; compatible brands follow from 16.
        if data[8:12] in HEIF_BRANDS:
            return "image/heic"
        compatible = data[16:64]
        if any(brand in compatible for brand in HEIF_BRANDS):
            return "image/heic"
    return None


def directly_usable(media_type: str, width: int, height: int, size: int) -> bool:
    """Whether the uploaded bytes can go to the API untouched.

    Format alone is not enough: a 12 MB PNG is a supported format the API
    still rejects, and so needs a full_jpg like a HEIC does.
    """
    return (media_type in READABLE
            and size <= MAX_VARIANT_BYTES
            and max(width, height) <= MAX_API_EDGE)


def _fit(img: Image.Image, max_edge: int) -> Image.Image:
    longest = max(img.width, img.height)
    if longest <= max_edge:
        return img
    scale = max_edge / longest
    return img.resize(
        (max(1, round(img.width * scale)), max(1, round(img.height * scale))),
        Image.LANCZOS,
    )


def _strip(img: Image.Image) -> Image.Image:
    """Return a copy carrying no metadata.

    Pillow propagates img.info through a save, so a PNG variant keeps EXIF
    and text chunks unless they are dropped deliberately.

    frombytes/tobytes, never putdata(list(getdata())): the latter materialises
    one Python tuple per pixel, which for a 40 Mpx image is several gigabytes
    — more than the container has — before any encoder allocates anything.
    """
    return Image.frombytes(img.mode, img.size, img.tobytes())


def _encode_jpeg(img: Image.Image, quality: int = JPEG_QUALITY) -> bytes:
    flat = img
    if flat.mode in ("RGBA", "LA"):
        canvas = Image.new("RGB", flat.size, (255, 255, 255))
        canvas.paste(flat, mask=flat.split()[-1])
        flat = canvas
    elif flat.mode != "RGB":
        flat = flat.convert("RGB")
    buf = io.BytesIO()
    _strip(flat).save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def _encode_png(img: Image.Image) -> bytes:
    keep = img if img.mode in ("RGB", "RGBA") else img.convert("RGBA")
    buf = io.BytesIO()
    _strip(keep).save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _bounded_jpeg(img: Image.Image, max_edge: int = MAX_EDGE
                  ) -> tuple[bytes, int, int]:
    """Encode within the 10 MB the API accepts.

    Returns the bytes AND the dimensions they actually carry: dropping
    quality is tried first, and only then resolution — but whichever gives
    way, the caller must record what it really got. A Variant whose width and
    height describe a size its bytes do not have is a lie that the CLI and
    the UI would both repeat.
    """
    candidate = _fit(img, max_edge)
    while True:
        for quality in (JPEG_QUALITY, 80, 65):
            data = _encode_jpeg(candidate, quality)
            if len(data) <= MAX_VARIANT_BYTES:
                return data, candidate.width, candidate.height
        if max(candidate.width, candidate.height) <= 400:
            # Nothing sensible is left to give; ship the smallest attempt and
            # let the caller's recorded dimensions match it.
            return data, candidate.width, candidate.height
        candidate = _fit(candidate, max(candidate.width, candidate.height) // 2)


def _build_variants(img: Image.Image, source_format: str, media_type: str,
                    original_size: int) -> list[Variant]:
    fitted = _fit(img, MAX_EDGE)
    variants: list[Variant] = []

    if source_format in LOSSLESS_FORMATS:
        png = _encode_png(fitted)
        if len(png) <= MAX_VARIANT_BYTES:
            variants.append(Variant("view_png", png, fitted.width, fitted.height))

    variants.append(Variant("view_jpg", *_bounded_jpeg(fitted)))

    if not directly_usable(media_type, img.width, img.height, original_size):
        variants.append(Variant("full_jpg", *_bounded_jpeg(img, MAX_API_EDGE)))
    return variants


def normalise(data: bytes) -> Normalised:
    media_type = detect_media_type(data)
    if media_type is None or not media_type.startswith("image/"):
        return Normalised("raw", media_type or "application/octet-stream",
                          [], None, None, None)

    try:
        with Image.open(io.BytesIO(data)) as opened:
            if opened.width * opened.height > MAX_SOURCE_PIXELS:
                raise ValueError(
                    f"source is {opened.width}x{opened.height}, over the "
                    f"{MAX_SOURCE_PIXELS} pixel limit"
                )
            source_format = opened.format or ""
            img = ImageOps.exif_transpose(opened)
            img.load()
            original = (img.width, img.height)
            # convert("RGBA") first: a direct convert("RGB") from a palette
            # image discards palette transparency before either encoder sees it.
            if img.mode == "P":
                img = (img.convert("RGBA") if "transparency" in img.info
                       else img.convert("RGB"))
            elif img.mode == "CMYK":
                img = img.convert("RGB")
            variants = _build_variants(img, source_format, media_type, len(data))
    except Exception as exc:  # noqa: BLE001 — every decoder failure is one outcome
        return Normalised("failed", media_type, [], None, None,
                          f"{type(exc).__name__}: {exc}")

    return Normalised("image", media_type, variants, original[0], original[1], None)


_XMP = re.compile(rb"<x:xmpmeta.*?</x:xmpmeta>", re.DOTALL)
_SCRUBBED = {"image/jpeg", "image/png", "image/webp", "image/heic"}


def scrub(data: bytes) -> bytes:
    """Remove location and camera metadata from an original, in place.

    The original is kept so `--full` and the web download hand out untouched
    pixels, so nothing is re-encoded: the EXIF block is overwritten with one
    that keeps only the orientation (without it the original would display
    sideways), zero-padded to the same length, and XMP is blanked with
    spaces. Same length means every offset in the container stays valid.

    In a JPEG every XMP APP1 segment is blanked whole, including extended
    XMP, whose packet is split across segments. A PNG has no offsets, so its
    text chunks (tEXt, zTXt, iTXt — compressed ones can carry XMP or a hex
    EXIF profile no byte search finds) are dropped and the CRCs recomputed.

    TIFF and BMP are left alone: in a TIFF the EXIF block is the file's own
    directory, and BMP carries none.
    """
    media_type = detect_media_type(data)
    if media_type not in _SCRUBBED:
        return data
    try:
        with Image.open(io.BytesIO(data)) as img:
            raw = img.info.get("exif") or b""
            orientation = img.getexif().get(0x0112)
    except Exception:  # noqa: BLE001 — undecodable: normalise() reports it
        return data

    out = bytearray(data)
    tiff = raw[6:] if raw.startswith(b"Exif\x00\x00") else raw
    if tiff:
        keep = Image.Exif()
        if orientation:
            keep[0x0112] = orientation
        replacement = keep.tobytes()[6:]
        at = data.find(tiff)
        if at < 0:
            # pillow_heif reports the block with its orientation reset (HEIF
            # rotates through irot), so it differs from the file by that value;
            # the header and length are the same.
            at = data.find(b"Exif\x00\x00" + tiff[:8])
            at = at + 6 if at >= 0 else -1
        if at >= 0 and len(replacement) <= len(tiff):
            out[at:at + len(tiff)] = replacement.ljust(len(tiff), b"\x00")
    if media_type == "image/jpeg":
        _blank_jpeg_xmp(out)
    elif media_type == "image/png":
        return _rewrite_png(out)
    else:
        for match in _XMP.finditer(data):
            out[match.start():match.end()] = b" " * (match.end() - match.start())
    return bytes(out)


_JPEG_XMP = (b"http://ns.adobe.com/xap/1.0/\x00",
             b"http://ns.adobe.com/xmp/extension/\x00")


def _blank_jpeg_xmp(jpeg: bytearray) -> None:
    """Blank every XMP APP1 payload after its namespace, segment by segment.

    A byte search for the packet would span an extended packet's segments
    and overwrite the markers between them."""
    pos = 2
    while pos + 4 <= len(jpeg) and jpeg[pos] == 0xFF:
        marker = jpeg[pos + 1]
        if marker == 0xFF:                          # fill byte
            pos += 1
            continue
        if marker in (0xD9, 0xDA):                  # EOI, start of scan
            return
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:  # no length field
            pos += 2
            continue
        end = pos + 2 + int.from_bytes(jpeg[pos + 2:pos + 4], "big")
        if marker == 0xE1:
            for ns in _JPEG_XMP:
                if jpeg[pos + 4:pos + 4 + len(ns)] == ns:
                    start = pos + 4 + len(ns)
                    jpeg[start:end] = b" " * max(0, min(end, len(jpeg)) - start)
                    break
        pos = end


_PNG_TEXT = {b"tEXt", b"zTXt", b"iTXt"}


def _rewrite_png(png: bytearray) -> bytes:
    out = bytearray(png[:8])
    pos = 8
    while pos + 12 <= len(png):
        (length,) = struct.unpack(">I", png[pos:pos + 4])
        end = pos + 8 + length
        if end + 4 > len(png):
            break
        if bytes(png[pos + 4:pos + 8]) not in _PNG_TEXT:
            out += png[pos:end]
            out += struct.pack(">I", zlib.crc32(png[pos + 4:end]))
        pos = end + 4
    out += png[pos:]
    return bytes(out)
