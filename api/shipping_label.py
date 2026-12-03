"""The shipping label of a test shipment, as a PNG (shown in the app) or a PDF (printed).

A 4x6 inch label at 150 dpi with the carrier, the tracking number as a Code 128
barcode, the recipient (name and point or address) and the parcel size. Each
fictional carrier has its own colour. "TEST - NOT A REAL SHIPMENT" is printed
across it: no carrier accepts it.
"""

from __future__ import annotations

import io
from typing import Any

from PIL import Image, ImageDraw, ImageFont

import shipping

WIDTH, HEIGHT = 600, 900
DPI = 150

# Code 128 bar widths (bar, space, bar, space, bar, space) for values 0..106.
_CODE128 = [
    "212222", "222122", "222221", "121223", "121322", "131222", "122213", "122312", "132212", "221213",
    "221312", "231212", "112232", "122132", "122231", "113222", "123122", "123221", "223211", "221132",
    "221231", "213212", "223112", "312131", "311222", "321122", "321221", "312212", "322112", "322211",
    "212123", "212321", "232121", "111323", "131123", "131321", "112313", "132113", "132311", "211313",
    "231113", "231311", "112133", "112331", "132131", "113123", "113321", "133121", "313121", "211331",
    "231131", "213113", "213311", "213131", "311123", "311321", "331121", "312113", "312311", "332111",
    "314111", "221411", "431111", "111224", "111422", "121124", "121421", "141122", "141221", "112214",
    "112412", "122114", "122411", "142112", "142211", "241211", "221114", "413111", "241112", "134111",
    "111242", "121142", "121241", "114212", "124112", "124211", "411212", "421112", "421211", "212141",
    "214121", "412121", "111143", "111341", "131141", "114113", "114311", "411113", "411311", "113141",
    "114131", "311141", "411131", "211412", "211214", "211232",
]
_STOP = "2331112"
_START_B = 104


def code128_modules(text: str) -> list[int]:
    """Bar and space widths (in modules) of [text] in Code 128 set B, with the checksum."""
    values = [_START_B] + [ord(char) - 32 for char in text]
    if any(value < 0 or value > 95 for value in values[1:]):
        raise ValueError("only printable ASCII can be encoded")
    checksum = (values[0] + sum(index * value for index, value in enumerate(values[1:], start=1))) % 103
    patterns = [_CODE128[value] for value in values + [checksum]] + [_STOP]
    return [int(width) for pattern in patterns for width in pattern]


def _font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    for name in (("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"), "Arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _fit(text: Any, limit: int) -> str:
    """One label line: long names and streets are cut, the label never overflows."""
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _barcode(draw: ImageDraw.ImageDraw, text: str, left: int, top: int, width: int, height: int) -> None:
    modules = code128_modules(text)
    total = sum(modules) + 20  # quiet zone of 10 modules on each side
    module = max(width // total, 1)
    x = left + (width - module * (total - 20)) // 2
    for index, size in enumerate(modules):
        if index % 2 == 0:
            draw.rectangle([x, top, x + size * module - 1, top + height], fill="black")
        x += size * module


def render(order: dict[str, Any]) -> Image.Image:
    """The label of [order] (it must have a shipment)."""
    shipment = order["shipment"]
    carrier = shipping.CARRIERS[shipment["carrier"]]
    colour = carrier["colour"]
    image = Image.new("RGB", (WIDTH, HEIGHT), "white")
    draw = ImageDraw.Draw(image)

    # Carrier band.
    draw.rectangle([0, 0, WIDTH, 110], fill=colour)
    draw.text((24, 22), carrier["name"], font=_font(38, bold=True), fill="white")
    service = {shipping.HOME: "HOME DELIVERY", shipping.PICKUP_POINT: "PICKUP POINT",
               shipping.LOCKER: "LOCKER"}[carrier["service"]]
    draw.text((24, 72), service, font=_font(22), fill="white")

    # Tracking number and barcode.
    tracking = shipment["tracking_number"]
    _barcode(draw, tracking, 24, 140, WIDTH - 48, 150)
    draw.text((WIDTH // 2, 310), tracking, font=_font(30, bold=True), fill="black", anchor="mt")

    # Recipient.
    recipient = shipment.get("recipient") or {}
    point = shipment.get("point")
    y = 380
    draw.line([24, y - 14, WIDTH - 24, y - 14], fill=colour, width=3)
    draw.text((24, y), "TO", font=_font(20, bold=True), fill=colour)
    draw.text((24, y + 30), _fit(recipient.get("name"), 30), font=_font(32, bold=True), fill="black")
    if point:
        lines = [point["name"], point["address"], f"{point['zip']} · {point['hours']}"]
    else:
        lines = [str(recipient.get("street") or ""), f"{recipient.get('zip') or ''} {recipient.get('city') or ''}"]
    for index, line in enumerate(lines):
        draw.text((24, y + 80 + index * 34), _fit(line, 38), font=_font(26), fill="black")

    # Sender area and parcel.
    y = 640
    draw.line([24, y - 14, WIDTH - 24, y - 14], fill=colour, width=3)
    draw.text((24, y), "FROM", font=_font(20, bold=True), fill=colour)
    draw.text((24, y + 28), _fit(f"{order.get('seller_name') or ''} · {shipment.get('sender_zip') or ''}", 40),
              font=_font(24), fill="black")
    size = shipping.PARCEL_SIZES[shipment["parcel_size"]]
    dims = "×".join(str(cm) for cm in size["max_cm"])
    draw.text((24, y + 70), f"PARCEL {shipment['parcel_size'].upper()} · max {size['max_kg']} kg · {dims} cm",
              font=_font(22, bold=True), fill="black")
    draw.text((24, y + 104), f"Order {str(order.get('order_id') or '')[:12]}", font=_font(20), fill="black")

    # Test banner.
    draw.rectangle([0, HEIGHT - 90, WIDTH, HEIGHT], fill=(198, 40, 40))
    draw.text((WIDTH // 2, HEIGHT - 45), "TEST - NOT A REAL SHIPMENT", font=_font(30, bold=True),
              fill="white", anchor="mm")
    return image


def png(order: dict[str, Any]) -> bytes:
    buffer = io.BytesIO()
    render(order).save(buffer, "PNG", optimize=True)
    return buffer.getvalue()


def pdf(order: dict[str, Any]) -> bytes:
    buffer = io.BytesIO()
    render(order).save(buffer, "PDF", resolution=DPI)
    return buffer.getvalue()
