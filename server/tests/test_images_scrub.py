"""Stored originals must not hand out where a photo was taken (audit finding 4).

The original is kept so `--full` can deliver untouched pixels, so metadata is
removed in place: the image data stays byte-identical and only the EXIF and
XMP blocks change (a PNG also loses its text chunks).
"""

import io

import pillow_heif
import pytest
from PIL import Image

from app import images

GPS_IFD = 0x8825
ORIENTATION = 0x0112
XMP = (b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF><rdf:Description '
       b'exif:GPSLatitude="52,31.2N"/></rdf:RDF></x:xmpmeta>')


def located_exif() -> bytes:
    exif = Image.Exif()
    exif[ORIENTATION] = 6
    exif[0x010F] = "PhoneMaker"                     # Make: also not ours to keep
    exif[GPS_IFD] = {1: "N", 2: (52.0, 31.0, 12.0), 3: "E", 4: (13.0, 24.0, 0.0)}
    return exif.tobytes()


def located(fmt: str) -> bytes:
    img = Image.new("RGB", (64, 48), "red")
    buf = io.BytesIO()
    if fmt == "HEIF":
        pillow_heif.from_pillow(img).save(buf, format="HEIF", exif=located_exif())
    elif fmt == "PNG":
        from PIL import PngImagePlugin
        info = PngImagePlugin.PngInfo()
        info.add_itxt("XML:com.adobe.xmp", XMP.decode())
        img.save(buf, fmt, exif=located_exif(), pnginfo=info)
    else:
        img.save(buf, fmt, exif=located_exif(), xmp=XMP)
    return buf.getvalue()


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP", "HEIF"])
def test_gps_and_camera_details_are_gone(fmt):
    data = located(fmt)
    with Image.open(io.BytesIO(data)) as before:
        assert before.getexif().get_ifd(GPS_IFD)     # the fixture is located

    scrubbed = images.scrub(data)

    with Image.open(io.BytesIO(scrubbed)) as after:
        exif = after.getexif()
        assert not exif.get_ifd(GPS_IFD)
        assert 0x010F not in exif
    assert b"GPSLatitude" not in scrubbed


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
def test_orientation_survives_so_the_original_still_shows_upright(fmt):
    with Image.open(io.BytesIO(images.scrub(located(fmt)))) as after:
        assert after.getexif().get(ORIENTATION) == 6


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP", "HEIF"])
def test_pixels_are_untouched(fmt):
    data = located(fmt)
    scrubbed = images.scrub(data)
    if fmt != "PNG":                                # PNG drops its text chunks
        assert len(scrubbed) == len(data)           # nothing re-encoded
    with Image.open(io.BytesIO(data)) as a, Image.open(io.BytesIO(scrubbed)) as b:
        assert a.tobytes() == b.tobytes()


def test_files_without_metadata_and_non_images_pass_through(png_bytes):
    assert images.scrub(png_bytes) == png_bytes
    assert images.scrub(b"plain text") == b"plain text"


def _png_with_text(add) -> bytes:
    from PIL import PngImagePlugin
    info = PngImagePlugin.PngInfo()
    add(info)
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), "red").save(buf, "PNG", pnginfo=info)
    return buf.getvalue()


@pytest.mark.parametrize("add", [
    lambda i: i.add_itxt("XML:com.adobe.xmp", XMP.decode(), zip=True),
    lambda i: i.add_text("Comment", XMP.decode(), zip=True),
    lambda i: i.add_text("Comment", XMP.decode()),
], ids=["compressed-itxt-xmp", "ztxt", "text"])
def test_png_text_chunks_are_dropped_also_when_compressed(add):
    data = _png_with_text(add)
    scrubbed = images.scrub(data)
    with Image.open(io.BytesIO(scrubbed)) as after:
        after.load()
        assert "GPSLatitude" not in repr(after.info)
        with Image.open(io.BytesIO(data)) as before:
            assert before.tobytes() == after.tobytes()


def _app1(payload: bytes) -> bytes:
    return b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload


EXT_NS = b"http://ns.adobe.com/xmp/extension/\x00"


def _jpeg_with_extended_xmp() -> bytes:
    """Standard XMP pointing at an extended packet split over two APP1s,
    the way Adobe writes XMP that exceeds one 64 KB segment."""
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), "red").save(buf, "JPEG")
    jpeg = buf.getvalue()
    guid = b"0123456789ABCDEF0123456789ABCDEF"
    standard = (b"http://ns.adobe.com/xap/1.0/\x00" + b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
                b'<rdf:RDF><rdf:Description xmpNote:HasExtendedXMP="' + guid +
                b'"/></rdf:RDF></x:xmpmeta>')
    packet = XMP
    half = packet.index(b"GPSLat") + 3               # split inside the tag
    parts = [packet[:half], packet[half:]]
    segments = _app1(standard)
    offset = 0
    for part in parts:
        segments += _app1(EXT_NS + guid + len(packet).to_bytes(4, "big")
                          + offset.to_bytes(4, "big") + part)
        offset += len(part)
    return jpeg[:2] + segments + jpeg[2:]


def _segments(jpeg: bytes) -> list[tuple[int, bytes]]:
    pos, out = 2, []
    while jpeg[pos] == 0xFF and jpeg[pos + 1] != 0xDA:
        length = int.from_bytes(jpeg[pos + 2:pos + 4], "big")
        out.append((jpeg[pos + 1], jpeg[pos + 4:pos + 2 + length]))
        pos += 2 + length
    return out


def _extended_xmp(jpeg: bytes) -> bytes:
    return b"".join(p[len(EXT_NS) + 40:] for m, p in _segments(jpeg)
                    if m == 0xE1 and p.startswith(EXT_NS))


def test_jpeg_extended_xmp_split_across_segments_is_blanked():
    data = _jpeg_with_extended_xmp()
    assert b"GPSLatitude" in _extended_xmp(data)     # the fixture is located
    scrubbed = images.scrub(data)
    assert b"GPSLatitude" not in _extended_xmp(scrubbed)
    assert b"GPSLat" not in scrubbed
    # Blanking must stay inside each segment: a packet match spanning two
    # APP1s would overwrite the marker and length between them.
    assert ([(m, len(p)) for m, p in _segments(scrubbed)]
            == [(m, len(p)) for m, p in _segments(data)])
    assert len(scrubbed) == len(data)
    with Image.open(io.BytesIO(data)) as a, Image.open(io.BytesIO(scrubbed)) as b:
        assert a.tobytes() == b.tobytes()
