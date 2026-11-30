"""
Customer quotation PDF for the Sales Quotation Module (2026-10-03).

Per Shruti: the sales person picks the client's options (decor, activities,
host, music, gifts...) in sales-leads.html, then downloads a branded PDF —
pictures, a price for each item and a grand total estimate — and sends it
to the customer on WhatsApp. Every category from the confirmation email's
"Services Booked" list is always shown, in the same order; one that wasn't
picked says "Not selected" instead of being left out.

Same split as invoice_builder.py: this module takes plain primitives only
(a dict assembled by routers/sales_leads.py's quotation endpoint) and never
touches the database. Image bytes are fetched up front with fetch_images()
and handed in; the builder never does network I/O itself.

Fonts: DM Sans (body) and Lora Bold (headings) — the site's own pair —
shipped in assets/fonts under the SIL Open Font License. DM Sans carries
the ₹ glyph, so amounts print as ₹ rather than the invoice's "Rs.".
"""
import asyncio
import io
import os
import re
import urllib.parse
from datetime import datetime
from typing import Dict, Iterable, Optional

import httpx
from PIL import Image as PILImage
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT, TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image, KeepTogether,
)

from catalogue_data import SITE_BASE_URL

# ─── brand tokens (site CSS variables / invoice_builder.py) ───────────────
PURPLE = colors.HexColor("#8A67BE")
PURPLE_DARK = colors.HexColor("#6C4AB6")
PINK = colors.HexColor("#E65A96")
PINK_DARK = colors.HexColor("#C2427A")
INK = colors.HexColor("#2D2140")
MUTED = colors.HexColor("#6B6480")
FAINT = colors.HexColor("#A79FB8")
LAV_BAND = colors.HexColor("#F5F0FF")
LAV_CARD = colors.HexColor("#EDE6FA")
LAV_RULE = colors.HexColor("#E4DAF5")
PINK_CARD = colors.HexColor("#FBECF1")
WHITE = colors.white
GREEN = colors.HexColor("#1E8A4C")

BUSINESS_NAME = "Wondershop Experiences"
BUSINESS_ADDRESS = "409, Ajmera Sikova, Ghatkopar West, Mumbai – 400086"
BUSINESS_PHONES = "+91 90044 35362 · +91 97422 40477"
BUSINESS_EMAIL = "contact@wondershopexperiences.com"
BUSINESS_WEB = "www.wondershopexperiences.com"

_HERE = os.path.dirname(os.path.abspath(__file__))
_ASSETS = os.path.join(_HERE, "assets")
_LOGO_PATH = os.path.join(_ASSETS, "logo-horizontal.png")
# Payment details + UPI QR (2026-10-16, per Shruti) — shown until the advance is paid.
_QR_PATH = os.path.join(_ASSETS, "payment-qr.png")
BANK_DETAILS = [
    ("Account name", "Wondershop Collective LLP"),
    ("Account no.", "18050200006539"),
    ("IFSC", "FDRL0001805"),
    ("Bank", "The Federal Bank Ltd"),
    ("Branch", "Mumbai Ghatkopar"),
    ("UPI ID", "wondershopcol26qr@fbl"),
]
# Repo root when running from a full checkout (local dev) — lets
# fetch_images() read img/... straight off disk instead of over HTTP. On
# Railway only backend/ is deployed, so this simply doesn't exist there.
_SITE_ROOT = os.path.dirname(_HERE)

# Section icons — the same colour illustrations the homepage uses.
SECTION_ICONS = {
    "Decor": "img/icons/icon-decor.png",
    "Activities": "img/icons/icon-activities.png",
    "Host": "img/icons/icon-host.png",
    "Music": "img/icons/icon-dj.png",
    "Pinata": "img/icons/icon-pinata.png",
    "E-Invite": "img/icons/icon-invite.png",
    "Photographer": "img/icons/icon-photographer.png",
    "Return Gifts": "img/icons/icon-gift.png",
    "Cake": "img/icons/icon-cake.png",   # 2026-10-07 — was missing (no icon)
}
MASCOT_PATH = "img/icons/icon-mascot-kids.png"

# ─── fonts ─────────────────────────────────────────────────────────────
_FONTS_READY = False
BODY, BODY_BOLD, HEAD = "Helvetica", "Helvetica-Bold", "Helvetica-Bold"
RUPEE = "Rs. "


def _register_fonts():
    global _FONTS_READY, BODY, BODY_BOLD, HEAD, RUPEE
    if _FONTS_READY:
        return
    _FONTS_READY = True
    fdir = os.path.join(_ASSETS, "fonts")
    try:
        pdfmetrics.registerFont(TTFont("WS-DMSans", os.path.join(fdir, "DMSans-Regular.ttf")))
        pdfmetrics.registerFont(TTFont("WS-DMSans-Bold", os.path.join(fdir, "DMSans-Bold.ttf")))
        pdfmetrics.registerFontFamily("WS-DMSans", normal="WS-DMSans", bold="WS-DMSans-Bold",
                                      italic="WS-DMSans", boldItalic="WS-DMSans-Bold")
        BODY, BODY_BOLD, RUPEE = "WS-DMSans", "WS-DMSans-Bold", "₹"
    except Exception:
        pass   # falls back to Helvetica + "Rs." — never fail a quote over a font
    try:
        pdfmetrics.registerFont(TTFont("WS-Lora-Bold", os.path.join(fdir, "Lora-Bold.ttf")))
        HEAD = "WS-Lora-Bold"
    except Exception:
        HEAD = BODY_BOLD


# ─── formatting helpers ──────────────────────────────────────────────────
def inr(amount) -> str:
    """Indian digit grouping: 123456 -> ₹1,23,456 (paise only when present)."""
    _register_fonts()
    if amount is None:
        return "—"
    v = float(amount)
    neg = v < 0
    v = abs(v)
    whole = int(v)
    paise = round((v - whole) * 100)
    if paise == 100:
        whole, paise = whole + 1, 0
    s = str(whole)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts) + "," + tail
    out = f"{RUPEE}{s}" + (f".{paise:02d}" if paise else "")
    return ("−" + out) if neg else out


def _x(s) -> str:
    """Escape text for reportlab Paragraph markup."""
    return (str(s if s is not None else "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _style(name, *, font=None, size=9.5, color=INK, leading=None, align=None, **kw):
    st = ParagraphStyle(name, fontName=font or BODY, fontSize=size, textColor=color,
                        leading=leading or size * 1.38, **kw)
    if align is not None:
        st.alignment = align
    return st


# ─── images ──────────────────────────────────────────────────────────────
_IMG_CACHE: Dict[str, bytes] = {}
_IMG_CACHE_MAX = 300


def _thumb(raw: bytes, size_px: int = 320, square: bool = True) -> Optional[bytes]:
    """Center-crop to a square (photos) and downscale, flattening any
    transparency onto white, so a quote with 20 photos stays a WhatsApp-
    friendly few hundred KB. Returns PNG for transparent art (icons), JPEG
    otherwise."""
    try:
        im = PILImage.open(io.BytesIO(raw))
        im.load()
    except Exception:
        return None
    has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
    if square:
        w, h = im.size
        side = min(w, h)
        im = im.crop(((w - side) // 2, (h - side) // 2, (w - side) // 2 + side, (h - side) // 2 + side))
        im = im.resize((size_px, size_px), PILImage.LANCZOS)
    else:
        im.thumbnail((size_px, size_px), PILImage.LANCZOS)
    buf = io.BytesIO()
    if has_alpha:
        im.convert("RGBA").save(buf, "PNG", optimize=True)
    else:
        im.convert("RGB").save(buf, "JPEG", quality=80, optimize=True)
    return buf.getvalue()


async def fetch_images(paths: Iterable[str], *, timeout: float = 8.0) -> Dict[str, bytes]:
    """Loads each site-relative image path (e.g. 'img/activity/act-slime.jpg')
    — from disk when this is a full checkout, otherwise from the live site —
    and returns {path: thumbnail bytes}. Anything that can't be loaded is
    simply missing from the result (the PDF then shows no picture for it);
    a slow or missing image never fails the quote."""
    wanted = [p for p in dict.fromkeys(p for p in paths if p)]
    out: Dict[str, bytes] = {}
    todo = []
    for p in wanted:
        if p in _IMG_CACHE:
            out[p] = _IMG_CACHE[p]
        else:
            todo.append(p)
    if not todo:
        return out

    async def one(client, path):
        raw = None
        local = os.path.join(_SITE_ROOT, *path.split("/"))
        if not path.startswith(("http://", "https://")) and os.path.isfile(local):
            try:
                with open(local, "rb") as fh:
                    raw = fh.read()
            except OSError:
                raw = None
        if raw is None and client is not None:
            try:
                # full URLs too (uploaded decor designs, 2026-11-19)
                r = await client.get(path if path.startswith(("http://", "https://")) else f"{SITE_BASE_URL}/{urllib.parse.quote(path)}")
                if r.status_code == 200:
                    raw = r.content
            except Exception:
                raw = None
        if raw is None:
            return
        is_icon = path.startswith("img/icons/")
        th = _thumb(raw, size_px=220 if is_icon else 320, square=not is_icon)
        if th:
            if len(_IMG_CACHE) >= _IMG_CACHE_MAX:
                _IMG_CACHE.pop(next(iter(_IMG_CACHE)))
            _IMG_CACHE[path] = th
            out[path] = th

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        await asyncio.gather(*(one(client, p) for p in todo))
    return out


def _img(data: Optional[bytes], w_mm: float, h_mm: Optional[float] = None):
    if not data:
        return None
    try:
        if h_mm is None:
            iw, ih = PILImage.open(io.BytesIO(data)).size
            h_mm = w_mm * ih / iw
        return Image(io.BytesIO(data), width=w_mm * mm, height=h_mm * mm)
    except Exception:
        return None


# ─── PDF ─────────────────────────────────────────────────────────────────
def quotation_filename(data: dict) -> str:
    who = (data.get("child_first_name") or data.get("client_name") or "Client").strip()
    safe = "".join(c for c in who if c.isalnum() or c in " -_").strip().replace(" ", "-") or "Client"
    kind = "Invoice" if data.get("invoice") else ("Party-Plan" if data.get("booked") else "Quotation")
    qno = "".join(c for c in str((data.get("invoice") or {}).get("number") or data.get("quote_no") or "") if c.isalnum() or c in "-_")
    return f"Wondershop-{kind}-{safe}-{qno}.pdf".replace("--", "-")


def _totals_block(story, notes, tt, tw, W):
    """The notes + totals box at the end of the quotation."""
    note_p = Paragraph("<br/><br/>".join(notes), _style("tn", size=8.4, color=MUTED, leading=11.6))
    tot_wrap = Table([[note_p, tt]], colWidths=[W - tw - 6 * mm, tw + 6 * mm])
    tot_wrap.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("LEFTPADDING", (1, 0), (1, 0), 6 * mm),
        ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(KeepTogether([Spacer(1, 1 * mm), tot_wrap]))
    story.append(Spacer(1, 7 * mm))


def build_quotation_pdf(data: dict, images: Dict[str, bytes]) -> bytes:
    """data — assembled by routers/sales_leads.py (_quotation_data):
      quote_no, issued_at_text, valid_until_text, prepared_by,
      party_title, client_name, details [(label, value)],
      sections [{label, not_selected, billed_separately, lines:[{name,
        details:[str], image, price, price_text, strike}]}],
      totals {subtotal, discount, estimate, gift_total, gift_mrp,
        has_unpriced}, extra_terms
    images — {site-relative path: bytes} from fetch_images()."""
    _register_fonts()
    buf = io.BytesIO()
    LM = RM = 14 * mm
    doc = SimpleDocTemplate(
        buf, pagesize=A4, leftMargin=LM, rightMargin=RM, topMargin=12 * mm, bottomMargin=20 * mm,
        title=f"Quotation {data.get('quote_no', '')} — {BUSINESS_NAME}",
        author=BUSINESS_NAME, subject=data.get("party_title") or "Party quotation",
    )
    W = A4[0] - LM - RM

    s_body = _style("body")
    s_small = _style("small", size=8.2, color=MUTED)
    s_tiny = _style("tiny", size=7.6, color=MUTED, leading=10.4)
    s_label = _style("label", size=7.6, color=colors.HexColor("#7B5DAE"), font=BODY_BOLD, leading=10)
    s_value = _style("value", size=9.6, font=BODY_BOLD, leading=12.4)
    s_h1 = _style("h1", font=HEAD, size=19, color=INK, leading=23)
    s_sec = _style("sec", font=HEAD, size=12.5, color=PURPLE_DARK, leading=15)
    s_item = _style("item", font=BODY_BOLD, size=10, leading=13)
    s_det = _style("det", size=8.4, color=MUTED, leading=11.4)
    s_price = _style("price", font=BODY_BOLD, size=10, align=TA_RIGHT, leading=13)
    s_price_note = _style("pnote", size=8, color=MUTED, align=TA_RIGHT, leading=10.5)

    story = []

    # ── header band: logo · QUOTATION meta ──────────────────────────────
    logo = None
    if os.path.isfile(_LOGO_PATH):
        try:
            logo = Image(_LOGO_PATH, width=46 * mm, height=46 * mm * 200 / 512)
        except Exception:
            logo = None
    left = [logo or Paragraph(_x(BUSINESS_NAME), _style("bn", font=HEAD, size=16)),
            Spacer(1, 2.5 * mm),
            Paragraph(f"{_x(BUSINESS_ADDRESS)}<br/>{_x(BUSINESS_PHONES)} · {_x(BUSINESS_EMAIL)}", s_tiny)]
    # booked=True (2026-10-06): a confirmed booking's party plan from the
    # bookings panel — no validity window, "Booking No." instead of quote.
    booked = bool(data.get("booked"))
    INV = data.get("invoice")   # invoice mode (2026-11-02): same layout, actual amounts paid
    meta_rows = [
        [Paragraph("INVOICE" if INV else ("PARTY PLAN" if booked else "QUOTATION"), _style("qt", font=HEAD, size=20, color=PURPLE_DARK, align=TA_RIGHT, leading=23))],
        [Paragraph(f"<font color='#7B5DAE'>{'Booking No.' if booked else 'Quote No.'}</font>&nbsp; <b>{_x(data.get('quote_no'))}</b>", _style("m1", size=8.8, align=TA_RIGHT))],
        [Paragraph(f"<font color='#7B5DAE'>Issued</font>&nbsp; {_x(data.get('issued_at_text'))}", _style("m2", size=8.8, align=TA_RIGHT))],
    ]
    if INV:
        meta_rows = [meta_rows[0],
                     [Paragraph(f"<font color='#7B5DAE'>Invoice No.</font>&nbsp; <b>{_x(INV.get('number'))}</b>", _style("mi", size=8.8, align=TA_RIGHT))],
                     [Paragraph(f"<font color='#7B5DAE'>Date</font>&nbsp; {_x(INV.get('date'))}", _style("md", size=8.8, align=TA_RIGHT))],
                     [Paragraph(f"<b>{_x(INV.get('status'))}</b>", _style("ms", size=9.5, color=(GREEN if INV.get('paid') else PINK_DARK), align=TA_RIGHT))]]
    if not booked:
        meta_rows.append([Paragraph(f"<b>Valid till {_x(data.get('valid_until_text'))}</b>", _style("m3", size=8.8, color=PINK_DARK, align=TA_RIGHT))])
    meta = Table(meta_rows, colWidths=[W * 0.46 - 10 * mm])
    meta.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "RIGHT"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                              ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 0.6),
                              ("BOTTOMPADDING", (0, 0), (-1, -1), 0.6)]))
    head = Table([[left, meta]], colWidths=[W * 0.54, W * 0.46])
    head.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), LAV_BAND),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5 * mm), ("RIGHTPADDING", (0, 0), (-1, -1), 5 * mm),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5 * mm), ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5 * mm),
        ("LINEBELOW", (0, 0), (-1, -1), 2.2, PINK),
    ]))
    story += [head, Spacer(1, 6 * mm)]

    # ── title + intro (mascot on the right) ─────────────────────────────
    title = data.get("party_title") or "Your Party Quotation"
    first = (data.get("client_first_name") or "").strip()
    intro = (
        (f"Hi {_x(first)}, thank you" if first else "Thank you")
        + (" for celebrating with Wondershop Experiences! Here is the invoice for your party, with what you "
           "paid for each service and the payments we received."
           if INV else
           " for booking with Wondershop Experiences! Here are all the details of your party — please go "
           "through them and let us know if anything needs to change."
           if booked else
           " for considering Wondershop Experiences! Here is the party plan we have put together for you, "
           "with a picture and an estimate for each service. Anything marked <i>Not selected</i> can still be "
           "added — just let us know.")
    )
    mascot = None if INV else _img(images.get(MASCOT_PATH), 34)
    title_cell = [Paragraph(_x(title), s_h1), Spacer(1, 1.6 * mm), Paragraph(intro, _style("intro", size=9.4, color=MUTED, leading=13.4))]
    if data.get("party_page_url") and not INV:
        # Digital party page link (2026-11-30, per Shruti) — photos & videos of
        # the decor options, host, shows and return gifts.
        title_cell += [Spacer(1, 2.2 * mm), Paragraph(
            f'<a href="{_x(data["party_page_url"])}" color="#C2427A"><u><b>See your party plan online — photos &amp; videos of your decor, host, shows and return gifts ↗</b></u></a>',
            _style("ppl", size=9.6, color=colors.HexColor("#C2427A"), leading=13))]
    t = Table([[title_cell, mascot or ""]], colWidths=[W - 40 * mm, 40 * mm])
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                           ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                           ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
    if INV:
        # Invoice (2026-11-02, per Shruti): a plain corporate header — who it's
        # billed to and the invoice details; nothing operational.
        s_k = _style("ik", size=8.6, color=MUTED, leading=12)
        s_v = _style("iv", size=9.6, leading=13)
        bill = [Paragraph("BILLED TO", s_label), Spacer(1, 1.2 * mm)] + [
            Paragraph(("<b>%s</b>" % _x(x)) if i == 0 else _x(x), s_v) for i, x in enumerate(INV.get("bill_to") or []) if x]
        kv = [(k, v) for k, v in (INV.get("details") or []) if v]
        det = [Paragraph("INVOICE DETAILS", s_label), Spacer(1, 1.2 * mm)]
        dt = Table([[Paragraph(_x(k), s_k), Paragraph("<b>%s</b>" % _x(v), s_v)] for k, v in kv], colWidths=[30 * mm, W / 2 - 38 * mm])
        dt.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                                ("TOPPADDING", (0, 0), (-1, -1), 0.6 * mm), ("BOTTOMPADDING", (0, 0), (-1, -1), 0.6 * mm)]))
        det.append(dt)
        hdr = Table([[bill, det]], colWidths=[W / 2, W / 2])
        hdr.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BACKGROUND", (0, 0), (0, 0), LAV_CARD), ("BACKGROUND", (1, 0), (1, 0), PINK_CARD),
            ("LEFTPADDING", (0, 0), (-1, -1), 4 * mm), ("RIGHTPADDING", (0, 0), (-1, -1), 4 * mm),
            ("TOPPADDING", (0, 0), (-1, -1), 3.5 * mm), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5 * mm),
        ]))
        story += [hdr, Spacer(1, 6 * mm)]
    else:
        story += [t, Spacer(1, 5 * mm)]

    # ── event details card (3 pairs per row) ────────────────────────────
    details = [] if INV else [(l, v) for l, v in (data.get("details") or []) if v not in (None, "")]
    if details:
        per_row = 3
        cells, row = [], []
        for label, value in details:
            row.append([Paragraph(_x(label).upper(), s_label), Paragraph(_x(value), s_value)])
            if len(row) == per_row:
                cells.append(row)
                row = []
        if row:
            cells.append(row + [""] * (per_row - len(row)))
        card = Table(cells, colWidths=[W / per_row] * per_row)
        card.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), LAV_CARD),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4 * mm), ("RIGHTPADDING", (0, 0), (-1, -1), 2 * mm),
            ("TOPPADDING", (0, 0), (-1, -1), 2.2 * mm), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.2 * mm),
            ("ROUNDEDCORNERS", [6, 6, 6, 6]),
        ]))
        story += [card, Spacer(1, 6 * mm)]

    # ── event schedule (2026-10-05, per Shruti) ─────────────────────────
    sched = [] if INV else [(t, i) for t, i in (data.get("schedule") or []) if t or i]
    if sched:
        s_st = _style("sch_t", font=BODY_BOLD, size=9.4, color=PURPLE_DARK, leading=12)
        s_si = _style("sch_i", size=9.4, leading=12)
        head = Paragraph("Event Schedule", _style("sch_h", font=HEAD, size=12.5, color=PURPLE, leading=15))
        rows = [[Paragraph(_x(t or "—"), s_st), Paragraph(_x(i), s_si)] for t, i in sched]
        tbl = Table(rows, colWidths=[30 * mm, W - 30 * mm])
        tbl.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4 * mm), ("RIGHTPADDING", (0, 0), (-1, -1), 2 * mm),
            ("TOPPADDING", (0, 0), (-1, -1), 1.6 * mm), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.6 * mm),
            ("LINEBELOW", (0, 0), (-1, -2), 0.4, colors.HexColor("#F1ECF8")),
        ]))
        story += [KeepTogether([head, Spacer(1, 2 * mm), tbl]), Spacer(1, 6 * mm)]

    # ── "Your party plan" sections ──────────────────────────────────────
    story.append(Paragraph("SERVICES" if INV else "YOUR PARTY PLAN", _style("pp", font=BODY_BOLD, size=9, color=PINK_DARK, leading=12)))
    story.append(Spacer(1, 2.5 * mm))

    IMG_W = 21 * mm
    PRICE_W = 33 * mm
    DESC_W = W - IMG_W - PRICE_W

    if INV:
        # 2026-11-07, per Shruti — corporate invoice: one plain list of line
        # items (Spy Treasure Hunt, Host, E-Invite...), no photos/icons/details.
        s_li = _style("li", size=9.8, color=INK, leading=13)
        s_r = _style("lir", size=9.8, align=TA_RIGHT)
        s_rb = _style("lia", size=9.8, font=BODY_BOLD, align=TA_RIGHT)
        s_rg = _style("lig", size=9.8, align=TA_RIGHT, color=colors.HexColor("#1E8A4C"))
        # 2026-11-29, per Shruti — Rate (list price) | Discount | Amount per
        # line, with a totals row, so the columns add up to the totals below.
        rows = [[Paragraph("<b>Item</b>", s_li), Paragraph("<b>Rate</b>", s_r), Paragraph("<b>Discount</b>", s_r), Paragraph("<b>Amount</b>", s_r)]]
        t_rate = t_disc = t_amt = 0.0
        for sec in data.get("sections") or []:
            if sec.get("not_selected") or not sec.get("lines") or sec.get("billed_separately"):
                continue
            label = sec["label"]
            for ln in sec["lines"]:
                if ln.get("link") and ln.get("price") is None:
                    continue   # profile / options link lines aren't bill items
                nm = str(ln.get("name") or "").strip()
                if label.lower() != "activities" and nm.lower() != label.lower() and label.lower() not in nm.lower():
                    nm = f"{label} – {nm}" if nm else label
                if ln.get("price") is not None:
                    amt = float(ln["price"]); rate = float(ln.get("strike") or amt); disc = max(0.0, rate - amt)
                    t_rate += rate; t_disc += disc; t_amt += amt
                    rows.append([Paragraph(_x(nm), s_li), Paragraph(inr(rate), s_r),
                                 Paragraph(("− " + inr(disc)) if disc > 0.5 else "—", s_rg if disc > 0.5 else s_r), Paragraph(inr(amt), s_rb)])
                else:
                    txt = _x(ln.get("price_text") or "")
                    rows.append([Paragraph(_x(nm), s_li), Paragraph("", s_r), Paragraph("", s_r), Paragraph(txt, s_rb)])
        rows.append([Paragraph("<b>Total</b>", s_li), Paragraph("<b>" + inr(t_rate) + "</b>", s_r),
                     Paragraph(("<b>− " + inr(t_disc) + "</b>") if t_disc > 0.5 else "—", s_rg if t_disc > 0.5 else s_r), Paragraph("<b>" + inr(t_amt) + "</b>", s_r)])
        CW = 26 * mm
        t = Table(rows, colWidths=[W - 3 * CW, CW, CW, CW], repeatRows=1)
        st = [("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
              ("LEFTPADDING", (0, 0), (-1, -1), 1.5 * mm), ("RIGHTPADDING", (0, 0), (-1, -1), 1.5 * mm),
              ("TOPPADDING", (0, 0), (-1, -1), 2 * mm), ("BOTTOMPADDING", (0, 0), (-1, -1), 2 * mm),
              ("LINEBELOW", (0, 0), (-1, 0), 0.8, LAV_RULE),
              ("LINEABOVE", (0, -1), (-1, -1), 0.8, LAV_RULE), ("BACKGROUND", (0, -1), (-1, -1), LAV_BAND)]
        for i in range(1, len(rows) - 1):
            st.append(("LINEBELOW", (0, i), (-1, i), 0.4, colors.HexColor("#F1ECF8")))
        INV["_line_total"] = round(t_amt, 2)
        t.setStyle(TableStyle(st))
        story.append(t)
        story.append(Spacer(1, 4.5 * mm))

    for sec in ([] if INV else (data.get("sections") or [])):
        label = sec["label"]
        icon = _img(images.get(SECTION_ICONS.get(sec.get("icon_key") or label, "")), 9.5)
        hdr_txt = _x(label)
        empty = sec.get("not_selected") or not sec.get("lines")
        if INV and empty:
            continue   # invoice: only the services used
        if sec.get("billed_separately") and not empty:
            hdr_txt += "&nbsp;&nbsp;<font name='%s' size='8' color='#C2427A'>BILLED SEPARATELY</font>" % BODY_BOLD
        if empty:
            # Nothing picked: one compact line — label and "Not selected".
            row = Table([[icon or "", Paragraph(hdr_txt, s_sec), Paragraph("Not selected", _style("nsr", size=9.2, color=FAINT, align=TA_RIGHT))]],
                        colWidths=[12 * mm, W - 12 * mm - PRICE_W, PRICE_W])
            row.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.4 * mm),
                ("LINEBELOW", (0, 0), (-1, -1), 0.8, LAV_RULE),
            ]))
            story.append(row)
            story.append(Spacer(1, 3.2 * mm))
            continue
        hdr = Table([[icon or "", Paragraph(hdr_txt, s_sec)]], colWidths=[12 * mm, W - 12 * mm])
        hdr.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.4 * mm),
            ("LINEBELOW", (0, 0), (-1, -1), 0.8, LAV_RULE),
        ]))
        rows = []
        for ln in sec["lines"]:
            desc = [Paragraph(_x(ln["name"]), s_item)]
            det = [d for d in (ln.get("details") or []) if d]
            if det:
                desc.append(Spacer(1, 0.8 * mm))
                # "~~₹1,500~~" in a detail line = struck-through list price
                # (2026-10-05, e.g. "70 kids × ~~₹1,500~~ ₹900 per child").
                desc.append(Paragraph("<br/>".join(re.sub(r"~~(.+?)~~", r"<strike>\1</strike>", _x(d)) for d in det), s_det))
            if ln.get("link"):   # a clickable link (decor options page, 2026-10-08)
                L = ln["link"]
                desc.append(Spacer(1, 0.8 * mm))
                desc.append(Paragraph(f'<a href="{_x(L["url"])}" color="#C2427A"><u>{_x(L.get("text") or L["url"])}</u></a>',
                                      _style("lnk", font=BODY_BOLD, size=9, color=colors.HexColor("#C2427A"))))
            price_cell = []
            if ln.get("strike"):
                # List price struck through above the quoted price (2026-10-05).
                price_cell.append(Paragraph(f'<strike>{inr(ln["strike"])}</strike>', s_price_note))
            if ln.get("price") is not None:
                price_cell.append(Paragraph(inr(ln["price"]), s_price))
            if ln.get("price_text"):
                price_cell.append(Paragraph(_x(ln["price_text"]), s_price_note if ln.get("price") is not None else
                                            _style("pt", font=BODY_BOLD, size=8.6, color=PURPLE_DARK, align=TA_RIGHT, leading=11)))
            rows.append([_img(images.get(ln.get("image") or ""), 18, 18) or "", desc, price_cell or ""])
        # Section header is row 0 of the same table (repeated if a long
        # section such as Activities runs onto the next page), so a heading
        # is never left alone at the bottom of a page.
        body = Table([[hdr, "", ""]] + rows, colWidths=[IMG_W, DESC_W, PRICE_W], repeatRows=1)
        st = [
            ("SPAN", (0, 0), (-1, 0)),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("LEFTPADDING", (1, 1), (1, -1), 1.5 * mm),
            ("TOPPADDING", (0, 0), (-1, -1), 2 * mm), ("BOTTOMPADDING", (0, 0), (-1, -1), 2 * mm),
            ("TOPPADDING", (0, 0), (-1, 0), 0), ("BOTTOMPADDING", (0, 0), (-1, 0), 0.5 * mm),
        ]
        for i in range(1, len(rows)):
            st.append(("LINEBELOW", (0, i), (-1, i), 0.4, colors.HexColor("#F1ECF8")))
        body.setStyle(TableStyle(st))
        story.append(KeepTogether([body]) if len(rows) <= 4 else body)
        story.append(Spacer(1, 4.5 * mm))

    # ── totals ───────────────────────────────────────────────────────────
    T = data.get("totals") or {}
    s_tl = _style("tl", size=9.6, color=INK)
    s_tr = _style("tr", size=9.6, font=BODY_BOLD, align=TA_RIGHT)
    sub_label = ("Total" if booked else "Total at list price") if T.get("discount") else "Total (all selected services)"
    trows = [[Paragraph(sub_label, s_tl), Paragraph(inr(T.get("subtotal") or 0), s_tr)]]
    if INV and INV.get("_line_total") is not None:
        # Invoice: the item table already shows rate, discount and amount, so
        # the totals start from the amount column (2026-11-29).
        _lt = float(INV["_line_total"]); _sp = round(_lt - float(T.get("estimate") or 0), 2)
        T = dict(T, subtotal=_lt, discount_items=0, discount_extra=max(0.0, _sp), discount=max(0.0, _sp))
        trows = [[Paragraph("Total", s_tl), Paragraph(inr(_lt), s_tr)]] if _sp > 0.5 else []
    if (T.get("discount_extra") and float(T["discount_extra"]) > 0.004) or float(T.get("discount_items") or 0) > 0.004:
        # Total (list prices) → Discount (item-wise sales quotes) → Special
        # discount (anything more on the total) → Grand Total (2026-11-20, per Shruti).
        g = colors.HexColor("#1E8A4C")
        if float(T.get("discount_items") or 0) > 0.004:
            trows.append([Paragraph("Discount", _style("dl", size=9.6, color=g)),
                          Paragraph("− " + inr(T["discount_items"]), _style("dr", size=9.6, font=BODY_BOLD, align=TA_RIGHT, color=g))])
        if float(T.get("discount_extra") or 0) > 0.004:
            trows.append([Paragraph("Special discount", _style("dl2", size=9.6, color=g)),
                          Paragraph("− " + inr(T["discount_extra"]), _style("dr2", size=9.6, font=BODY_BOLD, align=TA_RIGHT, color=g))])
    elif T.get("discount"):
        d = float(T["discount"])
        if d > 0:
            trows.append([Paragraph("Special discount", _style("dl", size=9.6, color=colors.HexColor("#1E8A4C"))),
                          Paragraph("− " + inr(d), _style("dr", size=9.6, font=BODY_BOLD, align=TA_RIGHT, color=colors.HexColor("#1E8A4C")))])
        else:
            # Total above the list prices (2026-10-09, per Shruti): never
            # show the difference as its own charge — just the total.
            trows = []
    n_plain = len(trows)
    gift_sep = bool(T.get("gift_total"))
    party_lbl = ("Party Grand Total" if gift_sep else "Grand Total") if data.get("booked") else ("Party Estimated Total" if gift_sep else "Estimated Total")
    trows.append([Paragraph(party_lbl, _style("gl", font=HEAD, size=13, color=WHITE, leading=16)),
                  Paragraph(inr(T.get("estimate") or 0), _style("gr", font=BODY_BOLD, size=15, color=WHITE, align=TA_RIGHT, leading=18))])
    _sav = float(T.get("savings") or 0)
    if _sav > 0.5 and not INV:
        # "You save" line under the total (2026-11-20, per Shruti).
        trows.append([Paragraph("Total savings on this party", _style("svl", font=BODY_BOLD, size=10.5, color=colors.HexColor("#1E8A4C"))),
                      Paragraph(inr(_sav), _style("svr", font=BODY_BOLD, size=12, color=colors.HexColor("#1E8A4C"), align=TA_RIGHT))])
    # Advance + balance under the party total (2026-10-25, per Shruti).
    if INV and INV.get("payments") is not None:
        for lbl, amt in INV["payments"]:
            trows.append([Paragraph(_x(lbl), s_tl), Paragraph(inr(amt), s_tr)])
        trows.append([Paragraph("<b>Balance due</b>", s_tl), Paragraph(inr(max(0, INV.get("balance") or 0)), s_tr)])
    elif T.get("advance") is not None:
        adv_lbl = "Advance paid" if T.get("advance_confirmed") else "Advance (to be paid)"
        trows.append([Paragraph(adv_lbl, s_tl), Paragraph(inr(T["advance"]), s_tr)])
        if T.get("balance") is not None:
            trows.append([Paragraph("<b>Balance due</b>", s_tl), Paragraph(inr(max(0, T["balance"])), s_tr)])
    tw = 96 * mm
    tt = Table(trows, colWidths=[tw * 0.58, tw * 0.42])
    tst = [
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4 * mm), ("RIGHTPADDING", (0, 0), (-1, -1), 4 * mm),
        ("TOPPADDING", (0, 0), (-1, -1), 2 * mm), ("BOTTOMPADDING", (0, 0), (-1, -1), 2 * mm),
        ("BACKGROUND", (0, n_plain), (-1, n_plain), PINK),
        ("TOPPADDING", (0, n_plain), (-1, n_plain), 3 * mm), ("BOTTOMPADDING", (0, n_plain), (-1, n_plain), 3 * mm),
        ("ROUNDEDCORNERS", [6, 6, 6, 6]),
    ]
    if n_plain:
        tst.append(("BACKGROUND", (0, 0), (-1, n_plain - 1), LAV_BAND))
    if len(trows) > n_plain + 1:
        tst.append(("BACKGROUND", (0, n_plain + 1), (-1, -1), LAV_BAND))
    tt.setStyle(TableStyle(tst))
    if gift_sep:
        # Second total: the separate Return Gifts bill (2026-10-25).
        g_rows = [[Paragraph("Return Gifts Total", _style("ggl", font=HEAD, size=12, color=WHITE, leading=15)),
                   Paragraph(inr(T["gift_total"]), _style("ggr", font=BODY_BOLD, size=13.5, color=WHITE, align=TA_RIGHT, leading=17))]]
        g_rows.append([Paragraph("Status", s_tl), Paragraph(_x("Paid" if T.get("gift_paid") else (T.get("gift_status") or "Pending stock confirmation")), s_tr)])
        gt_ = Table(g_rows, colWidths=[tw * 0.58, tw * 0.42])
        gt_.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4 * mm), ("RIGHTPADDING", (0, 0), (-1, -1), 4 * mm),
            ("TOPPADDING", (0, 0), (-1, -1), 2 * mm), ("BOTTOMPADDING", (0, 0), (-1, -1), 2 * mm),
            ("BACKGROUND", (0, 0), (-1, 0), PURPLE_DARK), ("BACKGROUND", (0, 1), (-1, -1), LAV_BAND),
            ("ROUNDEDCORNERS", [6, 6, 6, 6]),
        ]))
        tt = [tt, Spacer(1, 3 * mm), gt_]
    notes = []
    if T.get("gift_total"):
        notes.append(f"<b>Return gifts: {inr(T['gift_total'])}</b> — billed separately, after we confirm stock "
                     f"(not included in the party total). Paid 100% in advance via a separate payment link; "
                     f"delivery is extra, at actuals.")
    if T.get("has_unpriced"):
        notes.append("Items marked <i>Price on request</i> or <i>To be confirmed</i> are not included in the "
                     "Estimated Total; your Party Experience Lead will confirm them.")
    if not data.get("invoice"):
        notes.append("All prices are estimates for the details shown above (date, venue and number of kids).")
    if data.get("hide_total"):
        # 2026-10-07, per Shruti — "give an option to the user to hide total
        # from the quote as the user might want to show multiple combinations
        # of options": no totals box, just the per-item prices and a note.
        notes = ["<b>Prices are shown for each option.</b> Pick the combination that suits your party — "
                 "your Party Experience Lead will share the total for it."]
        if T.get("gift_total") or any(sec.get("billed_separately") and sec.get("lines") for sec in data.get("sections") or []):
            notes.append("Return gifts are billed separately, after we confirm stock.")
        notes.append("All prices are estimates for the details shown above (date, venue and number of kids).")
        story.append(Paragraph("<br/>".join(notes), _style("tn", size=8.6, color=MUTED, leading=12)))
        story.append(Spacer(1, 7 * mm))
    else:
        _totals_block(story, notes, tt, tw, W)

    # ── how to pay (until the advance is paid) ─────────────────────────────
    show_pay = data["payment_pending"] if "payment_pending" in data else not data.get("advance_paid")
    if show_pay and os.path.exists(_QR_PATH):
        s_lab = _style("bkl", size=8.6, color=MUTED, leading=12)
        s_val = _style("bkv", font=BODY_BOLD, size=9.2, color=INK, leading=12)
        rows = [[Paragraph(_x(k), s_lab), Paragraph(_x(v), s_val)] for k, v in BANK_DETAILS]
        bank = Table(rows, colWidths=[26 * mm, None])
        bank.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                  ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                                  ("TOPPADDING", (0, 0), (-1, -1), 0.8 * mm), ("BOTTOMPADDING", (0, 0), (-1, -1), 0.8 * mm)]))
        head = Paragraph(_x(data.get("pay_heading") or ("PAY THE ADVANCE TO CONFIRM YOUR BOOKING" if booked else "HOW TO PAY")), _style("payh", font=BODY_BOLD, size=8.6, color=PINK_DARK, leading=11))
        note = Paragraph("Scan with any UPI app (GPay, PhonePe, Paytm, BHIM) or pay by bank transfer, "
                         "then share the screenshot with us on WhatsApp.", _style("payn", size=8.2, color=MUTED, leading=11))
        qr_w = 34 * mm
        inner = Table([[head, ""], [[bank, Spacer(1, 2 * mm), note], Image(_QR_PATH, width=qr_w, height=qr_w)]],
                      colWidths=[W - qr_w - 14 * mm, qr_w + 7 * mm])
        inner.setStyle(TableStyle([
            ("SPAN", (0, 0), (1, 0)), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("ALIGN", (1, 1), (1, 1), "RIGHT"),
            ("BOX", (0, 0), (-1, -1), 0.8, LAV_RULE), ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FCFAFF")),
            ("LEFTPADDING", (0, 0), (-1, -1), 3.5 * mm), ("RIGHTPADDING", (0, 0), (-1, -1), 3.5 * mm),
            ("TOPPADDING", (0, 0), (-1, 0), 3 * mm), ("BOTTOMPADDING", (0, -1), (-1, -1), 3 * mm),
        ]))
        story.append(KeepTogether([inner, Spacer(1, 5 * mm)]))

    # ── terms ────────────────────────────────────────────────────────────
    terms = [
        "<b>Your booking.</b> These are the details of your confirmed party. Final designs, colours and "
        "timings are confirmed with you by your party manager; any change to the party details may change "
        "the total."
    ] if booked else [
        "<b>Tentative pricing.</b> This quotation is an estimate. Prices and inclusions are tentative and may "
        "change due to availability of artists, materials or slots, venue requirements, or changes to the "
        "party details.",
        f"<b>Valid for {int(data.get('valid_hours') or 72)} hours.</b> The prices in this quotation are valid for "
        f"{int(data.get('valid_hours') or 72)} hours from the time of issue "
        f"(till {_x(data.get('valid_until_text'))}). After that, the quotation will need to be re-reviewed "
        f"by our team.",
    ]
    terms += [
        "<b>Confidential.</b> This " + ("document" if booked else "quotation") + " has been prepared exclusively for you. It is not to be shared, "
        "forwarded or published without prior permission from Wondershop Experiences.",
    ]
    if booked:
        # 2026-10-12, per Shruti — the full website T&C on the party plan.
        from terms_data import WEBSITE_TERMS
        for c in WEBSITE_TERMS:
            body = []
            for kind, txt in c["parts"]:
                body.append(("• " if kind == "li" else "") + _x(txt))
            terms.append(f"<b>{_x(c['title'])}.</b><br/>" + "<br/>".join(body))
    else:
        terms.append(f"Full terms &amp; conditions: {BUSINESS_WEB}/terms.html")
    extra = (data.get("extra_terms") or "").strip()
    if extra:
        terms.append("<b>Also agreed:</b> " + _x(extra).replace("\n", "<br/>"))
    s_term = _style("term", size=8.2, color=INK, leading=11.4)
    trs = [[Paragraph(f"{i}.", _style("tn%i" % i, size=8.2, color=PURPLE_DARK, font=BODY_BOLD, leading=11.4)),
            Paragraph(txt, s_term)] for i, txt in enumerate(terms, 1)]
    tbox = Table([[Paragraph("TERMS &amp; CONDITIONS", _style("th", font=BODY_BOLD, size=8.6, color=PINK_DARK, leading=11)), ""]] + trs,
                 colWidths=[10 * mm, W - 10 * mm])
    tbox.setStyle(TableStyle([
        ("SPAN", (0, 0), (1, 0)),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOX", (0, 0), (-1, -1), 0.8, LAV_RULE),
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FCFAFF")),
        ("LEFTPADDING", (0, 0), (-1, -1), 3.5 * mm), ("RIGHTPADDING", (0, 0), (-1, -1), 3.5 * mm),
        ("RIGHTPADDING", (0, 1), (0, -1), 0.5 * mm), ("LEFTPADDING", (1, 1), (1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 1.4 * mm), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.4 * mm),
        ("TOPPADDING", (0, 0), (-1, 0), 3 * mm), ("BOTTOMPADDING", (0, -1), (-1, -1), 3 * mm),
    ]))
    tail = [tbox, Spacer(1, 5 * mm)]

    # ── sign-off ─────────────────────────────────────────────────────────
    by = (data.get("prepared_by") or "").strip()
    sign = (
        (f"Prepared by <b>{_x(by)}</b>, Wondershop Experiences. " if by else "")
        + f"Questions or changes? Call or WhatsApp us on <b>{_x(BUSINESS_PHONES)}</b> or write to {_x(BUSINESS_EMAIL)}."
    )
    tail.append(Paragraph(sign, _style("sign", size=8.8, color=MUTED, align=TA_CENTER, leading=12.4)))
    if INV:
        # no terms on the invoice — just a thank-you line
        story += [Spacer(1, 2 * mm), Paragraph("Thank you for celebrating with Wondershop Experiences! "
                  + f"Questions about this invoice? Call or WhatsApp <b>{_x(BUSINESS_PHONES)}</b> or write to {_x(BUSINESS_EMAIL)}.",
                  _style("sign", size=8.8, color=MUTED, align=TA_CENTER, leading=12.4))]
    else:
        story.append(KeepTogether(tail) if not booked else tail[0])
        if booked:
            story += tail[1:]

    quote_no = data.get("quote_no") or ""

    def on_page(canvas, _doc):
        canvas.saveState()
        y = 11 * mm
        canvas.setStrokeColor(PINK)
        canvas.setLineWidth(0.8)
        canvas.line(LM, y + 4.2 * mm, A4[0] - RM, y + 4.2 * mm)
        canvas.setFont(BODY, 7.2)
        canvas.setFillColor(MUTED)
        canvas.drawString(LM, y, "CONFIDENTIAL · Not to be shared without prior permission of Wondershop Experiences")
        canvas.drawRightString(A4[0] - RM, y, f"{quote_no} · Page {canvas.getPageNumber()}")
        canvas.restoreState()

    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)
    return buf.getvalue()
