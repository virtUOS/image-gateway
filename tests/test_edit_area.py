"""Edits with a mask: only the marked area of the picture may change."""

import base64
import io

import pytest
from PIL import Image, ImageDraw

from image_gateway.images import apply_area

from fakes import GREY, RED, png_bytes

URL = "/v1/images/edits"
BLUE = (0, 0, 200)
GREEN = (0, 160, 0)
SIZE = (320, 240)
BOX = (80, 60, 239, 179)  # the marked rectangle, both corners included


def mask_bytes(size=SIZE, box=BOX, mode="RGBA") -> bytes:
    """An OpenAI mask: opaque where the picture stays, transparent where it may change."""
    mask = Image.new(mode, size, (0, 0, 0, 255) if mode == "RGBA" else 0)
    if box and mode == "RGBA":
        ImageDraw.Draw(mask).rectangle(box, fill=(0, 0, 0, 0))
    buffer = io.BytesIO()
    mask.save(buffer, format="PNG")
    return buffer.getvalue()


def form(source=None, mask=None):
    source = png_bytes(BLUE, SIZE) if source is None else source
    mask = mask_bytes() if mask is None else mask
    return [
        ("image[]", ("in.png", source, "image/png")),
        ("mask", ("mask.png", mask, "image/png")),
    ]


def result(response) -> Image.Image:
    raw = base64.b64decode(response.json()["data"][0]["b64_json"])
    return Image.open(io.BytesIO(raw))


@pytest.fixture
def settings():
    """Without the watermark, so that the pixels show what the area edit did."""
    from image_gateway.config import Settings

    return Settings(upstream_url="http://vllm:8000", watermark=False)


async def test_only_the_marked_area_changes(client, upstream):
    upstream.color = GREEN
    r = await client.post(URL, data={"prompt": "a green box"}, files=form())
    assert r.status_code == 200, r.text
    image = result(r).convert("RGB")
    assert image.size == SIZE  # the model answered with 64x48
    assert image.getpixel((160, 120)) == GREEN
    left, top, right, bottom = BOX
    for x in range(0, SIZE[0]):
        for y in range(0, SIZE[1]):
            if not (left <= x <= right and top <= y <= bottom):
                assert image.getpixel((x, y)) == BLUE, (x, y)


async def test_the_mask_stays_in_the_gateway(client, upstream):
    await client.post(URL, data={"prompt": "x", "size": "512x512"}, files=form())
    body = upstream.requests[-1].content
    assert b'name="mask"' not in body and b'name="image[]"' in body
    # another size would shift the picture against the mask
    assert b"512x512" not in body and b"\r\n\r\nauto\r\n" in body


async def test_the_mask_belongs_to_the_first_image(client, upstream):
    upstream.color = GREEN
    files = [*form(), ("image[]", ("ref.png", png_bytes(GREY, (50, 50)), "image/png"))]
    r = await client.post(URL, data={"prompt": "x"}, files=files)
    assert r.status_code == 200 and result(r).size == SIZE
    assert result(r).convert("RGB").getpixel((0, 0)) == BLUE


async def test_a_photo_with_a_noted_rotation_is_turned_first(client, upstream):
    upstream.color = GREEN
    photo, exif, buffer = Image.new("RGB", SIZE, BLUE), Image.Exif(), io.BytesIO()
    exif[0x0112] = 6  # shown turned by 90 degrees, so the mask is 240 wide and 320 high
    photo.save(buffer, format="PNG", exif=exif)
    mask = mask_bytes(size=SIZE[::-1], box=(60, 80, 179, 239))
    r = await client.post(URL, data={"prompt": "x"}, files=form(buffer.getvalue(), mask))
    assert r.status_code == 200, r.text
    assert result(r).size == SIZE[::-1]
    assert result(r).convert("RGB").getpixel((120, 160)) == GREEN


async def test_a_harmful_result_in_the_area_is_still_blocked(client, upstream):
    upstream.color = RED
    everything = mask_bytes(box=(0, 0, *SIZE))
    r = await client.post(URL, data={"prompt": "x"}, files=form(mask=everything))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "content_policy_violation"


@pytest.mark.parametrize(
    ("mask", "reason"),
    [
        (b"not an image", "could not be read"),
        (mask_bytes(size=(64, 64), box=(5, 5, 9, 9)), "same size"),
        (mask_bytes(mode="L"), "transparent"),
        (mask_bytes(box=None), "transparent"),
    ],
)
async def test_an_unusable_mask_is_refused_before_editing(client, upstream, mask, reason):
    r = await client.post(URL, data={"prompt": "x"}, files=form(mask=mask))
    assert r.status_code == 400
    assert r.json()["error"]["param"] == "mask" and reason in r.json()["error"]["message"]
    assert upstream.requests == []


async def test_a_mask_sent_as_text_is_refused(client, upstream):
    files = [("image[]", ("in.png", png_bytes(BLUE, SIZE), "image/png"))]
    r = await client.post(URL, data={"prompt": "x", "mask": "aGFsbG8="}, files=files)
    assert r.status_code == 400 and r.json()["error"]["param"] == "mask"
    assert upstream.requests == []


async def test_edits_without_a_mask_still_change_the_whole_picture(client, upstream):
    upstream.color = GREEN
    files = [("image[]", ("in.png", png_bytes(BLUE, SIZE), "image/png"))]
    r = await client.post(URL, data={"prompt": "x"}, files=files)
    assert result(r).convert("RGB").getpixel((0, 0)) == GREEN


def test_the_edge_is_soft_inside_the_area():
    area = Image.new("L", SIZE, 0)
    ImageDraw.Draw(area).rectangle(BOX, fill=255)
    out = apply_area(Image.new("RGB", SIZE, (0, 0, 0)), Image.new("RGB", SIZE, "white"), area)
    row = [out.getpixel((x, 120))[0] for x in range(BOX[0] - 1, 160)]
    assert row[0] == 0 and row[-1] == 255
    assert row == sorted(row) and len(set(row)) > 3


def test_a_thin_mark_is_applied_in_full():
    area = Image.new("L", SIZE, 0)
    ImageDraw.Draw(area).line((0, 120, 319, 120), fill=255, width=2)
    out = apply_area(Image.new("RGB", SIZE, (0, 0, 0)), Image.new("RGB", SIZE, "white"), area)
    assert out.getpixel((160, 120)) == (255, 255, 255)


def test_transparency_outside_the_area_is_kept():
    source = Image.new("RGBA", SIZE, (10, 20, 30, 0))
    area = Image.new("L", SIZE, 0)
    ImageDraw.Draw(area).rectangle(BOX, fill=255)
    out = apply_area(source, Image.new("RGB", (64, 48), "white"), area)
    assert out.mode == "RGBA" and out.getpixel((0, 0)) == (10, 20, 30, 0)
    assert out.getpixel((160, 120)) == (255, 255, 255, 255)
