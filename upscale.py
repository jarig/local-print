"""Upscaling low-resolution images so they print sharply on A4.

A photo that looks fine on a phone can be far too small for a sheet of
paper: stretched across A4 its pixels become visible. This module decides
when that is the case and, if an OpenRouter API key is configured, asks an
image model to redraw the picture at a printable resolution.
"""
import math
import struct

import openrouter_images

# A4 in inches, portrait.
A4_INCHES = (210 / 25.4, 297 / 25.4)

# Below this an image looks soft or blocky once it fills an A4 page, so the
# upscale button is offered.
LOW_RES_DPI = 150

# What an upscale aims for: photo-quality print resolution.
TARGET_DPI = 300

# The model that redraws the image, and the custom output sizes it accepts.
MODEL = "openai/gpt-image-2"
MAX_EDGE = 3840
MAX_PIXELS = 8_294_400
MIN_PIXELS = 655_360
SIZE_STEP = 16
MAX_ASPECT = 3

PROMPT = (
    "Upscale this image to a higher resolution for printing. Reproduce it "
    "faithfully: keep exactly the same composition, framing, colours, "
    "lighting, text, faces and every detail. Only increase sharpness and "
    "clarity, and remove blur, noise and compression artefacts. Do not add, "
    "remove, move or restyle anything."
)


# --------------------------------------------------------------------------
# Deciding whether, and how far, to upscale
# --------------------------------------------------------------------------


def _page_inches(width, height):
    """A4 turned to match the picture, as printing will turn it."""
    short, long = A4_INCHES
    return (short, long) if height >= width else (long, short)


def print_dpi(width, height):
    """Resolution of the image when scaled to fill an A4 page."""
    page_width, page_height = _page_inches(width, height)
    return min(width / page_width, height / page_height)


def target_size(width, height):
    """The size to upscale to, or None if upscaling would not help.

    Aims for TARGET_DPI on A4, keeping the aspect ratio, within what the
    image model can produce.
    """
    if max(width, height) > MAX_ASPECT * min(width, height):
        return None

    scale = min(
        TARGET_DPI / print_dpi(width, height),
        MAX_EDGE / max(width, height),
        math.sqrt(MAX_PIXELS / (width * height)),
    )

    target_width = int(width * scale) // SIZE_STEP * SIZE_STEP
    target_height = int(height * scale) // SIZE_STEP * SIZE_STEP

    if target_width * target_height < MIN_PIXELS:
        return None
    if target_width <= width or target_height <= height:
        return None
    return target_width, target_height


def plan(width, height):
    """Describe an image's print quality and what an upscale would give."""
    # Rounded first, so the verdict agrees with the number shown.
    dpi = round(print_dpi(width, height))
    low_res = dpi < LOW_RES_DPI
    target = target_size(width, height) if low_res else None

    result = {
        "width": width,
        "height": height,
        "dpi": dpi,
        "low_res": low_res,
        "target": None,
    }
    if target:
        result["target"] = {
            "width": target[0],
            "height": target[1],
            "dpi": round(print_dpi(*target)),
        }
    return result


# --------------------------------------------------------------------------
# Reading an image's size without an imaging library
# --------------------------------------------------------------------------

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# Start-of-frame markers carry the dimensions. C4, C8 and CC share the range
# but mean something else.
JPEG_FRAME_MARKERS = set(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}

# Markers that stand alone, without a length field.
JPEG_STANDALONE_MARKERS = set(range(0xD0, 0xDA)) | {0x01}


def image_size(data):
    """(width, height) of a PNG or JPEG, read from its header.

    This is the stored size: a JPEG with an EXIF rotation displays with its
    edges swapped.
    """
    if data.startswith(PNG_SIGNATURE) and data[12:16] == b"IHDR":
        return struct.unpack(">II", data[16:24])

    if data.startswith(b"\xff\xd8"):
        offset = 2
        while offset + 4 <= len(data):
            if data[offset] != 0xFF:
                break
            marker = data[offset + 1]
            if marker == 0xFF:  # Fill byte before a marker.
                offset += 1
                continue
            if marker in JPEG_STANDALONE_MARKERS:
                offset += 2
                continue

            (length,) = struct.unpack(">H", data[offset + 2:offset + 4])
            if marker in JPEG_FRAME_MARKERS and offset + 9 <= len(data):
                height, width = struct.unpack(
                    ">HH", data[offset + 5:offset + 9]
                )
                return width, height
            offset += 2 + length

    raise ValueError("Could not read the image. Is it a valid JPEG or PNG?")


def image_suffix(data):
    """The file extension for PNG or JPEG bytes, judged by content alone."""
    if data.startswith(PNG_SIGNATURE):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    raise ValueError("The image must be a JPEG or PNG.")


# EXIF orientations 5 to 8 turn the picture a quarter, swapping its edges.
EXIF_ORIENTATION_TAG = 0x0112
QUARTER_TURN_ORIENTATIONS = {5, 6, 7, 8}


def _exif_orientation(exif):
    """The orientation in an EXIF block (after "Exif\\0\\0"), or 1."""
    order = {b"II": "<", b"MM": ">"}.get(exif[:2])
    if not order or len(exif) < 8:
        return 1

    (ifd,) = struct.unpack(order + "I", exif[4:8])
    if ifd + 2 > len(exif):
        return 1
    (count,) = struct.unpack(order + "H", exif[ifd:ifd + 2])

    for index in range(count):
        entry = ifd + 2 + index * 12
        if entry + 12 > len(exif):
            break
        tag, _kind = struct.unpack(order + "HH", exif[entry:entry + 4])
        if tag == EXIF_ORIENTATION_TAG:
            (value,) = struct.unpack(order + "H", exif[entry + 8:entry + 10])
            return value
    return 1


def jpeg_orientation(data):
    """The EXIF orientation of a JPEG, or 1 when it has none."""
    if not data.startswith(b"\xff\xd8"):
        return 1

    offset = 2
    while offset + 4 <= len(data):
        if data[offset] != 0xFF:
            break
        marker = data[offset + 1]
        if marker == 0xFF:
            offset += 1
            continue
        if marker in JPEG_STANDALONE_MARKERS:
            offset += 2
            continue
        # Start of scan: the headers are over.
        if marker == 0xDA:
            break

        (length,) = struct.unpack(">H", data[offset + 2:offset + 4])
        segment = data[offset + 4:offset + 2 + length]
        if marker == 0xE1 and segment.startswith(b"Exif\x00\x00"):
            return _exif_orientation(segment[6:])
        offset += 2 + length
    return 1


def displayed_size(data):
    """(width, height) of a PNG or JPEG as it is shown, EXIF rotation applied."""
    width, height = image_size(data)
    if jpeg_orientation(data) in QUARTER_TURN_ORIENTATIONS:
        return height, width
    return width, height


# --------------------------------------------------------------------------
# Upscaling
# --------------------------------------------------------------------------


def upscale(data, suffix, size, api_key=None):
    """Redraw the image at `size` (width, height).

    Returns (image bytes, media type).
    """
    return openrouter_images.edit(
        data,
        suffix,
        PROMPT,
        MODEL,
        {
            "size": f"{size[0]}x{size[1]}",
            "quality": "high",
            "output_format": "jpeg",
        },
        "Upscaling",
        api_key=api_key,
    )