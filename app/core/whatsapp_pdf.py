"""Mobile-sized order Bill and payment Receipt PDFs sent to customers on WhatsApp.

Layout follows the agreed samples ("pdf samples/Bill Sample.pdf" and "Receipt Sample.pdf"):
title, green tick, a green "Payment Received!" box with the amount, an info list, the items
with their images, the totals, a "Thank you!" (DM Sans Bold) and the BEAS Suite logo. Bills and receipts
also show what has been paid so far and what is still due, so a partial payment and the
payment that completes the order each get their own, up-to-date document.

Rendering only: every figure arrives ready in a `doc` dict built by whatsapp_service, so the
layout can be checked without a database. DM Sans (bundled) is used because it has the rupee
glyph; fpdf's core fonts do not.
"""
from __future__ import annotations

import io
import math
from pathlib import Path

from fpdf import FPDF
from fpdf.enums import XPos, YPos

_FONT_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts" / "dm-sans"
_LOGO = Path(__file__).resolve().parent.parent / "assets" / "images" / "beas-suite-logo.png"
_LOGO_RATIO = 511 / 600    # height / width of the logo file (600 x 511, trimmed to the artwork)
_FAMILY = "dmsans"

PAGE_W = 120.0      # mm -- a phone-shaped page, like the samples
MARGIN = 9.0
CONTENT_W = PAGE_W - 2 * MARGIN

GREEN = (30, 158, 74)
GREEN_DARK = (21, 92, 51)
GREEN_LIGHT = (227, 243, 232)
AMBER = (180, 110, 10)
AMBER_LIGHT = (253, 243, 222)
TEXT = (20, 24, 31)
MUTED = (100, 106, 115)
DIVIDER = (226, 228, 232)
CARD = (240, 241, 245)
SLATE = (45, 55, 72)

_ICON_COLOURS = {
    "doc": ((237, 233, 254), (139, 92, 246)),
    "person": ((219, 234, 254), (59, 130, 246)),
    "calendar": ((254, 226, 226), (239, 68, 68)),
    "wallet": ((220, 242, 228), (30, 158, 74)),
}


def money(value: float | int | None, decimals: bool = True) -> str:
    """Rupee sign and Indian digit grouping: ₹1,23,456.00 (or ₹1,23,456 without decimals)."""
    amount = float(value or 0)
    sign = "-" if amount < 0 else ""
    text = f"{abs(amount):.2f}"
    whole, frac = text.split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    if not decimals and frac == "00":
        return f"{sign}₹{whole}"
    return f"{sign}₹{whole}.{frac}"


# Receipt banner (Company Branding > Receipt Banner). Whatever the company uploads is fitted
# to ONE fixed shape here: scaled to cover 1200 x 600 px (2 : 1) and centre-cropped, then
# printed edge to edge across the top of the receipt.
BANNER_PX = (1200, 600)
BANNER_H = PAGE_W * BANNER_PX[1] / BANNER_PX[0]   # mm on the page (60 mm)


def fit_banner(data: bytes | None) -> bytes | None:
    """The company's banner image as a 1200 x 600 JPEG (cover + centre crop), or None when
    it is missing or not an image -- the receipt then prints without a banner."""
    if not data:
        return None
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(data)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGBA")
                flat = Image.new("RGB", img.size, (255, 255, 255))
                flat.paste(img, mask=img.split()[-1])
                img = flat
            else:
                img = img.convert("RGB")
            fitted = ImageOps.fit(img, BANNER_PX, method=Image.LANCZOS, centering=(0.5, 0.5))
            out = io.BytesIO()
            fitted.save(out, format="JPEG", quality=88, optimize=True)
            return out.getvalue()
    except Exception:  # noqa: BLE001 -- a bad upload must never stop the receipt
        return None


def _banner(pdf: "_Pdf", data: bytes) -> float:
    """Banner across the top, with a torn-paper (zigzag) lower edge. Returns its height."""
    pdf.image(io.BytesIO(data), x=0, y=0, w=PAGE_W, h=BANNER_H)
    tooth_w, tooth_h = 3.0, 1.6
    pdf.set_fill_color(255, 255, 255)
    x = 0.0
    while x < PAGE_W:
        pdf.polygon([(x, BANNER_H + 0.05), (x + tooth_w / 2, BANNER_H - tooth_h), (x + tooth_w, BANNER_H + 0.05)],
                    style="F")
        x += tooth_w
    return BANNER_H


class _Pdf(FPDF):
    def __init__(self, height: float) -> None:
        super().__init__(unit="mm", format=(PAGE_W, height))
        self.set_auto_page_break(False)
        self.set_margins(MARGIN, MARGIN, MARGIN)
        for style, name in (("", "Regular"), ("B", "Bold"), ("I", "Italic")):
            self.add_font(_FAMILY, style, str(_FONT_DIR / f"DMSans-{name}.ttf"))
        self.add_page()

    def font(self, size: float, style: str = "", colour: tuple = TEXT) -> None:
        self.set_font(_FAMILY, style, size)
        self.set_text_color(*colour)

    def centred(self, text: str, size: float, style: str = "", colour: tuple = TEXT, h: float | None = None) -> None:
        self.font(size, style, colour)
        self.set_x(MARGIN)
        self.cell(CONTENT_W, h or size * 0.45, text, align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    def divider(self, y: float) -> None:
        self.set_draw_color(*DIVIDER)
        self.set_line_width(0.3)
        self.line(MARGIN, y, PAGE_W - MARGIN, y)


def _tick(pdf: _Pdf, cx: float, cy: float, r: float = 7.5) -> None:
    """The green tick with short rays around it."""
    pdf.set_draw_color(*GREEN)
    pdf.set_line_width(0.9)
    for i in range(10):
        a = math.radians(i * 36 + 18)
        x1, y1 = cx + math.cos(a) * (r + 2.2), cy + math.sin(a) * (r + 2.2)
        x2, y2 = cx + math.cos(a) * (r + 4.6), cy + math.sin(a) * (r + 4.6)
        pdf.line(x1, y1, x2, y2)
    pdf.set_fill_color(*GREEN)
    pdf.ellipse(cx - r, cy - r, 2 * r, 2 * r, style="F")
    pdf.set_draw_color(255, 255, 255)
    pdf.set_line_width(1.5)
    pdf.line(cx - r * 0.42, cy + r * 0.02, cx - r * 0.1, cy + r * 0.36)
    pdf.line(cx - r * 0.1, cy + r * 0.36, cx + r * 0.45, cy - r * 0.3)


def _pending(pdf: _Pdf, cx: float, cy: float, r: float = 7.5) -> None:
    """Money still due: an amber circle with a white exclamation mark, drawn with shapes
    (no font glyph), in the tick's place. A thin amber ring around it, like the tick's rays."""
    pdf.set_draw_color(*AMBER)
    pdf.set_line_width(0.6)
    pdf.ellipse(cx - r - 2.6, cy - r - 2.6, 2 * (r + 2.6), 2 * (r + 2.6), style="D")
    pdf.set_fill_color(*AMBER)
    pdf.ellipse(cx - r, cy - r, 2 * r, 2 * r, style="F")
    pdf.set_fill_color(255, 255, 255)
    bar_w = r * 0.26
    pdf.rect(cx - bar_w / 2, cy - r * 0.55, bar_w, r * 0.68, style="F", round_corners=True,
             corner_radius=bar_w / 2)
    dot = r * 0.3
    pdf.ellipse(cx - dot / 2, cy + r * 0.3, dot, dot, style="F")


def _status_icon(doc: dict) -> str:
    """'tick' only when nothing is due; 'pending' for a bill and a part-paid receipt."""
    if doc.get("icon") in ("tick", "pending"):
        return doc["icon"]
    return "tick" if doc.get("headline_tone", "green") == "green" else "pending"


def _icon(pdf: _Pdf, kind: str, x: float, y: float, size: float = 8.0) -> None:
    bg, fg = _ICON_COLOURS[kind]
    pdf.set_fill_color(*bg)
    pdf.rect(x, y, size, size, style="F", round_corners=True, corner_radius=1.6)
    pdf.set_fill_color(*fg)
    pdf.set_draw_color(*fg)
    cx, cy = x + size / 2, y + size / 2
    if kind == "doc":
        pdf.rect(cx - 1.5, cy - 2.0, 3.0, 4.0, style="F", round_corners=True, corner_radius=0.4)
    elif kind == "person":
        pdf.ellipse(cx - 0.9, cy - 2.1, 1.8, 1.8, style="F")
        pdf.rect(cx - 1.8, cy + 0.1, 3.6, 1.9, style="F", round_corners=True, corner_radius=0.8)
    elif kind == "calendar":
        pdf.set_line_width(0.35)
        pdf.rect(cx - 1.9, cy - 1.6, 3.8, 3.5, style="D", round_corners=True, corner_radius=0.4)
        pdf.rect(cx - 1.9, cy - 1.6, 3.8, 0.9, style="F")
    else:  # wallet
        pdf.rect(cx - 2.1, cy - 1.5, 4.2, 3.0, style="F", round_corners=True, corner_radius=0.6)
        pdf.set_fill_color(*bg)
        pdf.ellipse(cx + 0.7, cy - 0.35, 0.8, 0.8, style="F")


def _gift(pdf: _Pdf, x: float, y: float) -> None:
    pdf.set_fill_color(*GREEN)
    pdf.rect(x, y + 1.4, 4.6, 3.4, style="F")
    pdf.rect(x - 0.3, y + 0.5, 5.2, 1.3, style="F")
    pdf.set_fill_color(255, 255, 255)
    pdf.rect(x + 2.0, y + 0.5, 0.6, 4.3, style="F")


def _sparkles(pdf: _Pdf, x: float, cy: float, direction: int) -> None:
    """Three short strokes fanning out from (x, cy): up, level and down. direction -1 = left."""
    pdf.set_draw_color(*GREEN)
    pdf.set_line_width(0.55)
    d = direction
    pdf.line(x, cy - 1.6, x + d * 2.6, cy - 3.0)
    pdf.line(x + d * 0.4, cy, x + d * 3.4, cy)
    pdf.line(x, cy + 1.6, x + d * 2.6, cy + 3.0)


def _image(pdf: _Pdf, data: bytes | None, x: float, y: float, size: float) -> None:
    pdf.set_fill_color(225, 227, 232)
    pdf.rect(x, y, size, size, style="F", round_corners=True, corner_radius=1.6)
    if not data:
        return
    try:
        pdf.image(io.BytesIO(data), x=x + 0.6, y=y + 0.6, w=size - 1.2, h=size - 1.2, keep_aspect_ratio=True)
    except Exception:  # noqa: BLE001 -- an unreadable product image must never stop the document
        return


def _text_lines(pdf: _Pdf, text: str, width: float) -> list[str]:
    return pdf.multi_cell(width, 4.2, text, dry_run=True, output="LINES") or [text]


NAME_MAX_LINES = 2


def _name_lines(pdf: _Pdf, name: str) -> list[str]:
    """The firm's name wrapped to the content width, at most NAME_MAX_LINES lines; a longer
    name is cut with "..." on the last line so the header never grows past two lines."""
    pdf.font(10, "B", SLATE)
    lines = [ln for ln in _text_lines(pdf, name, CONTENT_W) if ln.strip()] or [name]
    if len(lines) <= NAME_MAX_LINES:
        return lines
    last = lines[NAME_MAX_LINES - 1].rstrip()
    while last and pdf.get_string_width(last + "...") > CONTENT_W:
        last = last[:-1].rstrip()
    return lines[:NAME_MAX_LINES - 1] + [last + "..."]


def _render(doc: dict, height: float) -> tuple[_Pdf, float]:
    pdf = _Pdf(height)
    y = MARGIN + 2
    if doc.get("banner"):
        y = _banner(pdf, doc["banner"]) + 4

    # Title (+ the firm's name, as in the sample), so the customer sees who sent it
    pdf.set_y(y)
    pdf.centred(doc["title"], 20, "B", h=9)
    if doc.get("store_name"):
        for line in _name_lines(pdf, doc["store_name"]):
            pdf.centred(line, 10, "B", colour=SLATE, h=5.5)
    y = pdf.get_y() + 3

    # Green tick when nothing is due; an amber "pending" mark while money is due
    if _status_icon(doc) == "tick":
        _tick(pdf, PAGE_W / 2, y + 12)
    else:
        _pending(pdf, PAGE_W / 2, y + 12)
    y += 27

    # Headline box
    paid_in_full = doc.get("headline_tone", "green") == "green"
    box_bg, box_fg = (GREEN_LIGHT, GREEN_DARK) if paid_in_full else (AMBER_LIGHT, AMBER)
    pdf.set_fill_color(*box_bg)
    pdf.rect(MARGIN, y, CONTENT_W, 30, style="F", round_corners=True, corner_radius=3)
    pdf.set_y(y + 3.5)
    pdf.centred(doc["headline"], 14, "B", colour=box_fg, h=7)
    pdf.centred(money(doc["headline_amount"], decimals=False), 24, "B", colour=box_fg, h=11)
    pdf.centred(doc["headline_caption"], 8.5, colour=MUTED, h=4.5)
    y += 34

    # Info rows
    for icon, label, value in doc["info_rows"]:
        _icon(pdf, icon, MARGIN, y + 1.5)
        pdf.font(9, colour=MUTED)
        pdf.set_xy(MARGIN + 12, y + 1.5)
        pdf.cell(32, 8, label)
        pdf.font(9.5, "B")
        pdf.set_xy(MARGIN + 44, y + 1.5)
        pdf.cell(CONTENT_W - 44, 8, value)
        y += 11
        pdf.divider(y)
    y += 5

    # Items
    _gift(pdf, MARGIN, y)
    pdf.font(11, "B")
    pdf.set_xy(MARGIN + 7, y - 0.5)
    pdf.cell(60, 6, doc.get("items_heading", "Items Purchased"))
    y += 8
    img = 13.0
    for item in doc["items"]:
        name_w = CONTENT_W - img - 8 - 30
        pdf.font(9.5, "B")
        lines = _text_lines(pdf, item["name"], name_w)[:3]
        card_h = max(img + 4, 4.2 * len(lines) + 9)
        pdf.set_fill_color(*CARD)
        pdf.rect(MARGIN, y, CONTENT_W, card_h, style="F", round_corners=True, corner_radius=2.2)
        _image(pdf, item.get("image"), MARGIN + 2, y + (card_h - img) / 2, img)
        tx = MARGIN + img + 6
        ty = y + (card_h - (4.2 * len(lines) + 4.6)) / 2
        for i, line in enumerate(lines):
            pdf.set_xy(tx, ty + i * 4.2)
            pdf.font(9.5, "B")
            pdf.cell(name_w, 4.2, line)
        pdf.set_xy(tx, ty + 4.2 * len(lines) + 0.4)
        pdf.font(8, colour=MUTED)
        pdf.cell(name_w, 4.2, item["qty_label"])
        pdf.font(9.5, "B")
        pdf.set_xy(PAGE_W - MARGIN - 32, y + card_h / 2 - 2.5)
        pdf.cell(29, 5, money(item["amount"]), align="R")
        y += card_h + 2.5

    # Totals
    y += 1.5
    pdf.divider(y)
    y += 2.5
    for label, value in doc["totals"]:
        pdf.font(9)
        pdf.set_xy(MARGIN, y)
        pdf.cell(CONTENT_W / 2, 5.5, label)
        pdf.set_xy(MARGIN + CONTENT_W / 2, y)
        pdf.cell(CONTENT_W / 2, 5.5, value, align="R")
        y += 5.5
    y += 2
    pdf.divider(y)
    y += 3.5
    pdf.set_fill_color(*GREEN_LIGHT)
    pdf.rect(MARGIN, y, CONTENT_W, 11, style="F", round_corners=True, corner_radius=2.2)
    pdf.font(12, "B", GREEN_DARK)
    pdf.set_xy(MARGIN + 4, y + 2.5)
    pdf.cell(50, 6, "Total Amount")
    pdf.set_xy(MARGIN + CONTENT_W / 2, y + 2.5)
    pdf.cell(CONTENT_W / 2 - 4, 6, money(doc["total"]), align="R")
    y += 15

    # Payment status: what has been paid so far and what is still due
    summary = doc.get("payment_summary")
    if summary:
        pdf.set_draw_color(*DIVIDER)
        pdf.set_line_width(0.3)
        box_h = 6.5 * len(summary["rows"]) + 13
        pdf.rect(MARGIN, y, CONTENT_W, box_h, style="D", round_corners=True, corner_radius=2.2)
        pdf.font(10, "B")
        pdf.set_xy(MARGIN + 4, y + 3)
        pdf.cell(40, 5.5, "Payment Status")
        badge_bg, badge_fg = (GREEN_LIGHT, GREEN_DARK) if summary["settled"] else (AMBER_LIGHT, AMBER)
        pdf.font(8, "B", badge_fg)
        badge_w = pdf.get_string_width(summary["label"]) + 6
        pdf.set_fill_color(*badge_bg)
        bx = PAGE_W - MARGIN - 4 - badge_w
        pdf.rect(bx, y + 3, badge_w, 5.5, style="F", round_corners=True, corner_radius=2.7)
        pdf.set_xy(bx, y + 3)
        pdf.cell(badge_w, 5.5, summary["label"], align="C")
        ry = y + 10.5
        for label, value, strong in summary["rows"]:
            pdf.font(9, "B" if strong else "", TEXT if strong else MUTED)
            pdf.set_xy(MARGIN + 4, ry)
            pdf.cell(CONTENT_W / 2, 5.5, label)
            pdf.font(9, "B" if strong else "", TEXT)
            pdf.set_xy(MARGIN + CONTENT_W / 2, ry)
            pdf.cell(CONTENT_W / 2 - 4, 5.5, value, align="R")
            ry += 6.5
        y += box_h + 5

    # Thank you -- DM Sans Bold, with the sample's green sparkle marks either side
    pdf.set_y(y)
    pdf.font(26, "B", GREEN_DARK)
    text_w = pdf.get_string_width("Thank you!")
    pdf.centred("Thank you!", 26, "B", GREEN_DARK, h=13)
    _sparkles(pdf, PAGE_W / 2 - text_w / 2 - 3.5, y + 6.8, -1)
    _sparkles(pdf, PAGE_W / 2 + text_w / 2 + 3.5, y + 6.8, 1)
    pdf.set_y(y + 14)
    pdf.centred("Thank you for your order.", 8.5, colour=MUTED, h=4.5)
    pdf.centred(doc["keep_note"], 8.5, colour=MUTED, h=4.5)
    y = pdf.get_y() + 4.5

    # BEAS Suite logo, centred, a third of the page wide (as in the sample)
    logo_w = PAGE_W * 0.33
    pdf.image(str(_LOGO), x=(PAGE_W - logo_w) / 2, y=y, w=logo_w, h=logo_w * _LOGO_RATIO)
    return pdf, y + logo_w * _LOGO_RATIO


def render(doc: dict) -> bytes:
    """The PDF bytes. Laid out once on a tall page to measure, then on a page that fits."""
    _, end = _render(doc, 3000)
    pdf, _ = _render(doc, end + MARGIN)
    return bytes(pdf.output())
