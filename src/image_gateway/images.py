"""Image decoding/encoding, request-size helpers, edits of an area and the visible AI label."""

import base64
import io
import re

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

SIZE_RE = re.compile(r"^([1-9][0-9]*)x([1-9][0-9]*)$")
FORMATS = {"png": "PNG", "jpeg": "JPEG", "jpg": "JPEG", "webp": "WEBP"}

# Visible label: text height as a share of the shorter side, never below 12 px so it stays
# readable at 512 px. A label too wide for a small image shrinks, down to 6 px.
LABEL_HEIGHT_RATIO = 0.03
LABEL_MIN_PX = 12
LABEL_SHRINK_MIN_PX = 6
LABEL_BOX_FILL = (0, 0, 0, 140)
LABEL_TEXT_FILL = (255, 255, 255, 235)

# Width of the soft edge of an edited area, as a share of the shorter side.
AREA_EDGE_RATIO = 0.005


class BadImage(ValueError):
    pass


def parse_size(size: str) -> tuple[int, int] | None:
    match = SIZE_RE.match(size)
    return (int(match.group(1)), int(match.group(2))) if match else None


def decode_bytes(data: bytes) -> Image.Image:
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception as exc:  # PIL raises many types for broken input
        raise BadImage(str(exc)) from exc
    return image


def decode_b64(data: str) -> Image.Image:
    try:
        raw = base64.b64decode(data, validate=True)
    except Exception as exc:
        raise BadImage(str(exc)) from exc
    return decode_bytes(raw)


def upright(image: Image.Image) -> Image.Image:
    """The image as people see it: a rotation noted in the file (EXIF) is applied."""
    return ImageOps.exif_transpose(image)


def edit_area(mask: Image.Image, size: tuple[int, int]) -> Image.Image:
    """The area an edit may change, 255 where the mask is transparent.

    Masks work as in OpenAI's API: a picture of the same size whose transparent part marks what
    to change. BadImage says what is wrong with any other.
    """
    if mask.size != size:
        raise BadImage("mask must have the same size as the image.")
    if not has_transparency(mask):
        raise BadImage("mask must be transparent where the image may change.")
    area = ImageChops.invert(mask.convert("RGBA").getchannel("A"))
    if area.getbbox() is None:
        raise BadImage("mask has no transparent area, so nothing could change.")
    return area


def apply_area(source: Image.Image, edited: Image.Image, area: Image.Image) -> Image.Image:
    """`source` with `edited` inside `area`. Outside it every pixel stays as it was.

    Image models change the whole picture, also when they get a mask, and may round its size.
    """
    if edited.size != source.size:
        edited = edited.resize(source.size, Image.Resampling.LANCZOS)
    # A blurred area is at half strength on its border. Only the upper half counts, so the soft
    # edge lies inside the area and never touches a pixel outside it.
    edge = max(1, round(min(source.size) * AREA_EDGE_RATIO))
    soft = area.filter(ImageFilter.GaussianBlur(edge)).point(lambda v: max(0, 2 * v - 255))
    soft = ImageChops.darker(soft, area)
    if soft.getextrema()[1] < 250:  # a mark too thin for a soft edge
        soft = area
    mode = "RGBA" if has_transparency(source) else "RGB"
    return Image.composite(edited.convert(mode), source.convert(mode), soft)


def encode(image: Image.Image, output_format: str, compression: int = 100) -> tuple[bytes, str]:
    """The encoded image and the format it was written in (PNG, JPEG or WEBP).

    An unknown output_format falls back to PNG.
    """
    fmt = FORMATS.get(output_format.lower(), "PNG")
    buffer = io.BytesIO()
    if fmt == "PNG":
        image.save(buffer, format="PNG", compress_level=4)
    else:
        if fmt == "JPEG" and image.mode not in ("RGB", "L"):
            image = image.convert("RGB")
        image.save(buffer, format=fmt, quality=max(1, min(int(compression), 100)))
    return buffer.getvalue(), fmt


def has_transparency(image: Image.Image) -> bool:
    return image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info


def label_font(size: int) -> ImageFont.FreeTypeFont:
    """Pillow's built-in font, so no font files are needed. It covers printable ASCII only."""
    return ImageFont.load_default(size=size)


def _measure(text: str, size: int):
    font = label_font(size)
    bbox = font.getbbox(text)
    pad = max(2, size // 3)
    return font, bbox, pad, bbox[2] - bbox[0] + 2 * pad, bbox[3] - bbox[1] + 2 * pad


def add_label(image: Image.Image, text: str) -> Image.Image:
    """A copy of `image` with `text` on a dark box in the bottom-right corner.

    Transparent images stay transparent outside the label; everything else comes back as RGB.
    It does not raise for small images: what does not fit is clipped.
    """
    width, height = image.size
    size = max(LABEL_MIN_PX, round(min(width, height) * LABEL_HEIGHT_RATIO))
    margin = max(1, size // 2)
    font, bbox, pad, box_w, box_h = _measure(text, size)
    room = width - 2 * margin
    if box_w > room:
        size = max(LABEL_SHRINK_MIN_PX, size * room // box_w)
        margin = max(1, size // 2)
        font, bbox, pad, box_w, box_h = _measure(text, size)

    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    right, bottom = width - margin, height - margin
    left, top = right - box_w, bottom - box_h
    draw.rectangle((left, top, right - 1, bottom - 1), fill=LABEL_BOX_FILL)
    draw.text((left + pad - bbox[0], top + pad - bbox[1]), text, font=font, fill=LABEL_TEXT_FILL)
    labelled = Image.alpha_composite(image.convert("RGBA"), overlay)
    return labelled if has_transparency(image) else labelled.convert("RGB")
