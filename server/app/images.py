# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

# Photograph validation shared by the upload endpoint and its tests.
# Image.verify() alone accepts truncated JPEG data, and a damaged PNG raises
# SyntaxError there. Decode the pixels once, so a stored photograph is always
# one that the PDF/ZIP export can render later.

from io import BytesIO
import struct
from PIL import Image

MAX_PIXELS = 40000000
IMAGE_ERRORS = (OSError, SyntaxError, ValueError, struct.error, Image.DecompressionBombError)


class InvalidImage(ValueError):
    """The uploaded bytes are not an acceptable, fully decodable JPEG/PNG."""


def complete_jpeg_end(data):
    """Check a decoded JPEG for its own end marker, allowing trailing data."""
    # A phone can embed a complete preview in Exif. Skip length-delimited
    # segments so that its end marker cannot stand in for the camera image.
    if not data.startswith(b"\xff\xd8"):
        return False
    offset = 2
    saw_scan = False
    while offset < len(data):
        offset = data.find(b"\xff", offset)
        if offset == -1:
            return False
        while offset < len(data) and data[offset] == 0xFF:
            offset += 1
        if offset == len(data):
            return False
        marker = data[offset]
        offset += 1
        if marker == 0xD9:
            return saw_scan
        if marker == 0xD8:
            return False
        if marker in (0x00, 0x01) or 0xD0 <= marker <= 0xD7:
            # Stuffed bytes and standalone markers have no length.
            continue
        if marker == 0xDA:
            saw_scan = True
        length = int.from_bytes(data[offset:offset + 2], "big")
        if length < 2:
            return False
        offset += length
    return False


def complete_png_end(data):
    """Check the final chunk of a decoded PNG, allowing trailing file padding."""
    # Pillow's verify() stops at the IEND header without reading its CRC.
    # IEND has no payload, so its length, type and checksum are constant.
    offset = 8  # PNG signature
    while offset + 8 <= len(data):
        if data[offset + 4:offset + 8] == b"IEND":
            return data.startswith(b"\0\0\0\0IEND\xae\x42\x60\x82", offset)
        length = int.from_bytes(data[offset:offset + 4], "big")
        offset += 12 + length  # length, type, payload and CRC
    return False


def inspect_image(data):
    """Decode a JPEG/PNG or raise InvalidImage. Uploads also check end markers."""
    try:
        with Image.open(BytesIO(data), formats=["JPEG", "PNG"]) as image:
            kind = image.format
            if kind not in ("JPEG", "PNG"):
                raise InvalidImage("Fotografia deve ser JPEG ou PNG")
            if image.width * image.height > MAX_PIXELS:
                raise InvalidImage("Imagem excede 40 MP")
            image.verify()
        # verify() invalidates the object and does not decode image data.
        with Image.open(BytesIO(data), formats=[kind]) as image:
            if kind == "JPEG":
                image.draft("RGB", (160, 160))
            image.load()
    except InvalidImage:
        raise
    except IMAGE_ERRORS as error:
        raise InvalidImage("Imagem inválida") from error
    return "image/jpeg" if kind == "JPEG" else "image/png"
