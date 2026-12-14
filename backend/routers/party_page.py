"""
Digital party page, full plan — 2026-12-14, per Shruti.

  "digital party link should have all sections - decor, activities, music,
   host, gifts etc."

decor-options.html?p=<lead_id>.<sig> loads the whole party plan — every
section of the quotation / party plan PDF (decor, activities, host, music,
photographer, invites, piñata, gifts, add-ons…) with photos, details and
prices — from GET /api/party-page/{lead_id}/{sig}. No login: the signature
(HMAC of the lead id) is the access, so a link can't be guessed by changing
the number. Works for sales leads (quotation) and bookings (party plan).
"""
import hashlib
import hmac
import logging
import re
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException

from config import settings
from database import database

logger = logging.getLogger(__name__)
router = APIRouter()
SITE = "https://www.wondershopexperiences.com"


def party_sig(lead_id: int) -> str:
    key = f"{settings.SECRET_KEY}|party-page".encode()
    return hmac.new(key, f"party:{int(lead_id)}".encode(), hashlib.sha256).hexdigest()[:20]


def party_token(lead_id: int) -> str:
    return f"{int(lead_id)}.{party_sig(lead_id)}"


def _img(p) -> Optional[str]:
    p = str(p or "")
    if not p:
        return None
    if p.startswith("http"):
        return p
    if p.startswith("aref:"):
        from routers.decor_refs import activity_photo_url
        return activity_photo_url(p[5:])
    if p.startswith("img/") or p.startswith("/img/"):
        from urllib.parse import quote
        return SITE + "/" + quote(p.lstrip("/"))
    return None


@router.get("/party-page/{lead_id}/{sig}")
async def public_party_page(lead_id: int, sig: str):
    if not hmac.compare_digest(sig or "", party_sig(lead_id)):
        raise HTTPException(status_code=404, detail="This link is not valid.")
    lead = await database.fetch_one("SELECT lead_id, is_booking, status, lead_origin FROM leads WHERE lead_id = :id",
                                    values={"id": lead_id})
    if not lead or lead["status"] == "Cancelled":
        raise HTTPException(status_code=404, detail="This party plan is not available.")
    try:
        if lead["is_booking"]:
            from booking_quote import booking_quotation_data
            data, _paths = await booking_quotation_data(lead_id, settings.ADMIN_PASSWORD)
        else:
            from routers.sales_leads import _get_lead_row, _full_detail, _quotation_data
            d = await _full_detail(await _get_lead_row(lead_id))
            try:
                from routers.decor_refs import website_ref_options
                await website_ref_options()
            except Exception:
                pass
            data, _paths = _quotation_data(d, datetime.utcnow())
    except HTTPException:
        raise
    except Exception:
        logger.exception(f"Party page #{lead_id} failed")
        raise HTTPException(status_code=500, detail="Couldn't load the party plan. Please try again.")
    # the customer's own decor reference picture, if there is one
    ref_url = None
    try:
        from routers.decor_refs import current_for_lead
        ref = await current_for_lead(lead_id)
        ref_url = (ref or {}).get("image_url")
    except Exception:
        pass
    sections = []
    for s in data.get("sections") or []:
        if s.get("not_selected") or s.get("internal"):
            continue
        lines = []
        for ln in s.get("lines") or []:
            img = ln.get("image")
            lines.append({
                "name": ln.get("name") or "",
                "details": [re.sub(r"~~(.+?)~~", r"\1", str(x)) for x in (ln.get("details") or []) if x],
                "image": ref_url if img == "__decor_ref__" else _img(img),
                "price": ln.get("price"), "strike": ln.get("strike"), "price_text": ln.get("price_text"),
                "link": ln.get("link"),
            })
        if lines:
            sections.append({"label": s.get("label"), "lines": lines, "billed_separately": bool(s.get("billed_separately"))})
    T = data.get("totals") or {}
    return {
        "title": data.get("party_title") or "Your party plan",
        "client": data.get("client_first_name") or "",
        "booked": bool(data.get("booked")),
        "details": [d for d in (data.get("details") or []) if isinstance(d, (list, tuple)) and len(d) == 2
                    and d[1] and str(d[0]).lower() not in ("phone", "email", "mobile", "prepared for")],
        "sections": sections,
        "total": T.get("estimate"), "savings": T.get("savings") or 0, "gift_total": T.get("gift_total") or 0,
        "has_unpriced": bool(T.get("has_unpriced")),
        "party_page_url": data.get("party_page_url"),
    }
