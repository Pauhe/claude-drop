"""Stored originals must not hand out where a photo was taken (audit finding 4).

The original is kept so `--full` can deliver untouched pixels, so metadata is
removed in place: the image data stays byte-identical and only the EXIF and
XMP blocks change.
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
    assert len(scrubbed) == len(data)               # nothing re-encoded
    with Image.open(io.BytesIO(data)) as a, Image.open(io.BytesIO(scrubbed)) as b:
        assert a.tobytes() == b.tobytes()


def test_files_without_metadata_and_non_images_pass_through(png_bytes):
    assert images.scrub(png_bytes) == png_bytes
    assert images.scrub(b"plain text") == b"plain text"
