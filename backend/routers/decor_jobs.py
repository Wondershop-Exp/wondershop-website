"""
Decorator job card — 2026-11-16, per Shruti.

  "help make a job card for decorators and team ... we'll start with the
   decorator first" — age, venue, date, maps link, decor reference pic,
   decor components breakup (welcome poster, balloon bunches, main decor,
   welcome board, welcome arch, custom requests), materials provided by us
   (flex, cutouts, welcome poster), materials brought by them (stand, balloons,
   age foil balloon / light, cake table), pickup location for the flex, and
   completion photos from the decorator.

Decisions (same day):
  * Lives on the booking page; pre-filled from the booking, the team fills
    in what's missing.
  * Sent as a WhatsApp image + short text + a link; the team copy-pastes the
    message for now. English only.
  * Decorators have very basic phones and little schooling: no confirm /
    "picked up" steps for them — they only open the link and send photos.
  * The decorator never sees the client's name or phone — only the Wondershop
    coordinator. The event is called "Sun, 22nd Nov | Ghatkopar | Premium
    Decor 4:30PM" (the time is the ready-by time). The child's name is shown
    only when the decorator needs it for the work (name lights / letters),
    on that request alone.
  * Three times: venue handover, ready by, venue packup. Agreed amount shown.
  * Optional "to return" box (lights, extension cables lent to them).
  * Completion photos are uploaded through the link (preferred over WhatsApp);
    the team can still upload ones that came on WhatsApp.
  * No quotes for now.

Two trust models, like routers/packaging.py:
  /admin/decor-job/...   the team (X-Admin-Password, admin only — the amount
                         is a payout, so not in security.SALES_ALLOWED).
  /decor-job/{token}     the decorator's link: no login, the long random
                         token IS the access control. Only ever looked up by
                         its exact token; never lists anything.

The link shows `auto` — the booking details frozen when the team last saved
the card — so what the decorator sees is what the team checked and sent.
Tables: decor_job_cards, decor_job_photos (migration 088).
"""
import json
import logging
import re
import secrets
from datetime import date, datetime
from typing import Any, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, File, Form, Header, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel

from database import database
from routers.admin import _require_admin, _to_ist_str

logger = logging.getLogger(__name__)
router = APIRouter()

SITE = "https://www.wondershopexperiences.com"
MAX_IMG_BYTES = 8 * 1024 * 1024
# Completion videos (2026-11-21, per Shruti — "can we give an option to upload
# videos also"): a short walk-around clip from the decorator's phone. Videos
# can't be shrunk on a basic phone, so a 30-second clip is the practical cap.
MAX_VIDEO_BYTES = 30 * 1024 * 1024
_VIDEO_BRANDS = (b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"M4V ", b"qt  ", b"3gp4", b"3gp5", b"3gp6",
                 b"3g2a", b"dash", b"mmp4", b"MSNV", b"XAVC")
TIERS = ("Classic", "Premium", "Luxury", "Signature")


def _api_base() -> str:
    from routers.decor_refs import PUBLIC_API_BASE
    return PUBLIC_API_BASE


def _img_url(token: str) -> str:
    return f"{_api_base()}/api/decor-job/img/{token}"


def link_for(token: str) -> str:
    return f"{SITE}/decor-job.html?t={token}"


def _sniff(raw: bytes) -> Optional[str]:
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[4:8] == b"ftyp" and raw[8:12] in _VIDEO_BRANDS:
        return ("video/quicktime" if raw[8:12] == b"qt  " else
                "video/3gpp" if raw[8:11] in (b"3gp", b"3g2") else "video/mp4")
    if raw[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    return None


def _box_type(p: dict) -> str:
    return "video" if (p or {}).get("type") == "video" else "photo"


def _j(v, default):
    if v is None:
        return default
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return default


def _s(v, n: int = 300) -> str:
    return re.sub(r"[ \t]+", " ", str(v if v is not None else "")).strip()[:n]


# ─── formatting ────────────────────────────────────────────────────────────

def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def fmt_date(v: Any) -> str:
    """'2026-11-22' -> 'Sun, 22nd Nov'."""
    try:
        d = v if isinstance(v, date) else date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError):
        return _s(v, 40)
    return f"{d.strftime('%a')}, {_ordinal(d.day)} {d.strftime('%b')}"


def ready_default(event_time: Any) -> str:
    """Decor ready by = 1 hour before the party (2026-12-22, per Shruti), as HH:MM."""
    t = _s(event_time, 40)
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*([AaPp]\.?\s*[Mm]\.?)?", t)
    if not m:
        return t
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").upper().replace(".", "").replace(" ", "")
    if ap:
        h = (0 if h == 12 else h) + (12 if ap == "PM" else 0)
    if h > 23 or mi > 59:
        return t
    tot = max(0, h * 60 + mi - 60)
    return f"{tot // 60:02d}:{tot % 60:02d}"


def fmt_time(v: Any) -> str:
    """'16:30' / '4:30 PM' -> '4:30PM'; '15:00' -> '3PM'. Anything else as typed."""
    t = _s(v, 40)
    if not t:
        return ""
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*([AaPp]\.?\s*[Mm]\.?)?", t)
    if not m:
        return t
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").upper().replace(".", "").replace(" ", "")
    if ap:
        if h == 12:
            h = 0
        if ap == "PM":
            h += 12
    if h > 23 or mi > 59:
        return t
    return f"{(h % 12) or 12}{(':%02d' % mi) if mi else ''}{'AM' if h < 12 else 'PM'}"


def _first(v: Any) -> str:
    parts = [p.strip() for p in re.split(r"\s*(?:,|/|&|\band\b)\s*", str(v or "")) if p.strip()]
    return parts[0] if parts else ""


def _age(v: Any) -> str:
    m = re.search(r"\d{1,2}", _first(v))
    return str(int(m.group(0))) if m else ""


# ─── booking -> auto details ──────────────────────────────────────────────

async def _auto_from_booking(lead_id: int, pw: Optional[str]) -> dict:
    """Booking details the job card shows, read from the booking page itself
    (the same data the party plan PDF uses)."""
    from routers.admin import get_booking_detail
    from event_naming import area_of

    d = await get_booking_detail(lead_id, pw)
    fields = {f["field_key"]: f for s in d["sections"] for f in s["fields"]}

    def val(key):
        f = fields.get(key)
        if not f or f.get("removed"):
            return ""
        v = f.get("assigned_value") if f.get("is_direct_write") and f.get("assigned_value") else f.get("customer_choice")
        return _s(v, 500)

    def cust(key):
        f = fields.get(key)
        if not f or f.get("removed"):
            return ""
        return _s(f.get("customer_choice"), 2000)

    venue = val("venue")

    def remark(key):
        f = fields.get(key)
        if not f or f.get("removed"):
            return ""
        txt = re.sub(r"\[[^\]]{0,60}\]\s*", "", str(f.get("remarks") or ""))   # drop "[Shruti, 02/12 8PM]"
        return _s(" ".join(x.strip() for x in txt.splitlines() if x.strip()), 800)

    loc = val("location_type")
    outdoor = bool(re.search(r"terrace|garden|lawn|turf|outdoor|open[- ]air|poolside|rooftop|ground", f"{loc} {venue}", re.I))
    out = {
        "event_date": (val("event_date") or str(d.get("event_date") or ""))[:10],
        "event_time": val("event_time"),
        "handover": val("venue_handover_time"),
        "packup": val("packup_time"),
        "packup_strict": val("packup_strict").strip().lower() in ("yes", "true", "1"),
        "venue": venue,
        "maps": val("venue_maps_link"),
        "area": area_of(venue, val("city")),
        "age": _age(val("child_ages")),
        "child_name": (_first(val("child_names")).split(" ") or [""])[0].title(),
        "kids": val("kids_count"),
        # Client's decor requests from the sales quote (2026-12-06, per Shruti)
        "decor_requests": remark("svc_decor"),
        "location_type": loc, "outdoor": outdoor,
        "theme": val("theme"),
        "package": "Decor", "decor_name": "", "spec": [], "addons": [], "pictures": [],
    }

    # Decor line, its inclusions and add-ons — exactly as on the party plan.
    final_id = ""
    quote_img = ""
    try:
        from booking_quote import booking_quotation_data
        data, _paths = await booking_quotation_data(lead_id, pw)
        final_id = data.get("decor_design_id") or ""
        sec = next((s for s in data.get("sections") or [] if s.get("label") == "Decor"), None)
        lines = (sec or {}).get("lines") or []
        main = next((ln for ln in lines if not str(ln.get("name") or "").startswith("Add-on")), None)
        if main:
            nm = _s(main.get("name"), 120)
            out["decor_name"] = nm
            tier = next((t for t in TIERS if re.search(r"\b" + t + r"\b", nm, re.I)), "")
            out["package"] = f"{tier} Decor" if tier else (nm if "decor" in nm.lower() else (nm + " Decor" if nm else "Decor"))
            from catalogue_data import DECOR_REFERENCE_NOTE
            out["spec"] = [x for x in (main.get("details") or []) if x and x != DECOR_REFERENCE_NOTE
                           and not str(x).startswith("Design as per")][:6]
            img = main.get("image")
            if img and str(img).startswith("img/"):
                quote_img = SITE + "/" + quote(str(img))
        out["addons"] = [_s(str(ln.get("name"))[len("Add-on: "):], 80) for ln in lines
                         if str(ln.get("name") or "").startswith("Add-on: ")]
    except Exception:
        logger.exception(f"Decor job card #{lead_id}: couldn't read the decor from the party plan")

    # Straight from the booking's fields too (2026-11-16): the party plan's
    # Decor line needs the pricing to be there; these don't.
    try:
        import catalogue_data as cat
        from routers.admin import _resolve_decor_override
        if not final_id:
            final_id = cust("addon_decor_design").partition("|")[0].strip()
        nm = cust("svc_decor")
        if nm and not out["decor_name"]:
            out["decor_name"] = _s(nm, 120)
            tier = next((t for t in TIERS if re.search(r"\b" + t + r"\b", nm, re.I)), "")
            out["package"] = f"{tier} Decor" if tier else (nm if "decor" in nm.lower() else nm + " Decor")
        if nm and not out["spec"]:
            ref = _resolve_decor_override(nm) or {}
            res = cat.resolve_decor(ref.get("id"), ref.get("p")) if ref.get("id") else None
            if res:
                incl = [f"{l}: {v}" for l, v, na in res["spec"] if not na]
                out["spec"] = [" · ".join(incl[i:i + 3]) for i in range(0, len(incl), 3)][:6]
        addons = list(out["addons"])
        for key, name in (("addon_decor_cake_table", "Cake Table"), ("addon_decor_age_light", "Age Light"),
                          ("addon_decor_cutouts", "Cutouts"), ("addon_decor_welcome", "Welcome Arch + Welcome Board"),
                          ("addon_decor_welcome_board", "Welcome Board"), ("addon_decor_welcome_arch", "Welcome Arch")):
            if cust(key).lower() == "yes" and name.lower() not in {a.lower() for a in addons}:
                addons.append(name)
        try:
            for c in json.loads(cust("addon_decor_custom") or "[]"):
                n = _s((c or {}).get("name"), 80) if isinstance(c, dict) else ""
                if n and n.lower() not in {a.lower() for a in addons}:
                    addons.append(n)
        except (TypeError, ValueError):
            pass
        out["addons"] = addons
    except Exception:
        logger.exception(f"Decor job card #{lead_id}: couldn't read the decor fields")

    out["pictures"] = await _decor_pictures(lead_id, cust("svc_decor"), final_id, quote_img)
    # Venue section (2026-12-02): every photo / video of the place + the floor plans,
    # for the team to pick what the decorator gets (no longer added automatically).
    out["venue_media"] = await _venue_media_all(lead_id)
    out["floor_plans"] = await _floor_plans(lead_id)
    return out


async def _decor_pictures(lead_id: int, decor_value: str, final_id: str, quote_img: str) -> List[dict]:
    """Every decor picture the booking has, so the card shows what the team
    picked (2026-11-16, per Shruti — "I created a custom decor using image
    uploaded on top. the same image should come here. similarly, if I select a
    decor from the decor dropdown, that should be shown here"):
      1. the decor reference picture uploaded on the booking,
      2. the finalized design (Build-a-Birthday design picker),
      3. the decor picked in the Decor dropdown (catalogue design or a
         website-uploaded design), else the booking's website decor pick.
    Duplicates dropped. The team can untick any of them for the decorator."""
    import catalogue_data as cat
    from routers.decor_refs import current_for_lead, item_with_image, website_ref_options
    pics: List[dict] = []

    def add(url, label):
        if url and url not in {p["url"] for p in pics}:
            pics.append({"url": url, "label": label})

    def site(path):
        return SITE + "/" + quote(str(path)) if path and str(path).startswith("img/") else ""

    async def ref_url(rid: str) -> str:
        if rid.startswith("ref-") and rid[4:].isdigit():
            it = await item_with_image(int(rid[4:]))
            return (it or {}).get("image_url") or ""
        return ""

    try:
        ref = await current_for_lead(lead_id)
        add((ref or {}).get("image_url"), "Uploaded decor picture")
    except Exception:
        logger.exception(f"Decor job card #{lead_id}: uploaded decor picture")
    try:
        if final_id:
            url = await ref_url(final_id) or site((cat.decor_option(final_id) or {}).get("image"))
            add(url, "Finalized design")
    except Exception:
        logger.exception(f"Decor job card #{lead_id}: finalized design picture")
    try:
        url = ""
        v = (decor_value or "").strip()
        if v:
            web = next((o for o in await website_ref_options(refresh=False) if o.get("value") == v), None)
            url = (web or {}).get("image") or ""
            if not url:
                from routers.admin import _resolve_decor_override
                r = _resolve_decor_override(v) or {}
                res = cat.resolve_decor(r.get("id"), r.get("p")) if r.get("id") else None
                url = site((res or {}).get("image_path"))
        if not url:   # a website booking: the decor picked in Build-a-Birthday
            row = await database.fetch_one("SELECT builder_snapshot FROM leads WHERE lead_id = :id", values={"id": lead_id})
            d = (_j(row["builder_snapshot"], {}) if row else {}).get("decor") or {}
            did = str(d.get("id") or "")
            url = await ref_url(did) if did.startswith("ref-") else site((cat.resolve_decor(did, d.get("p")) or {}).get("image_path")) if did else ""
        add(url or quote_img, "Decor selected")
    except Exception:
        logger.exception(f"Decor job card #{lead_id}: selected decor picture")
    return pics


# ─── decor-area photos from the venue form / recce ────────────────────────
# 2026-11-21, per Shruti — "in decorator job card, add the photo of decor area
# if available in the recce form". Photos tagged Decor / Decor – front / left
# / right / Wide – whole room on this party's venue form (customer or recce),
# plus the same tags on the party's final venue in the venue master. Served
# through a signed link of their own, so the decorator never gets the venue
# form's link (which can edit the form).
DECOR_AREA_TAGS = [("decor_front", "Decor area – front"), ("decor_left", "Decor area – left side"),
                   ("decor_right", "Decor area – right side"), ("decor_wide", "Whole room"), ("decor", "Decor area")]
MAX_VENUE_PHOTOS = 6


def _venue_sig(mid: int) -> str:
    import hashlib
    import hmac
    from config import settings
    key = f"{settings.SECRET_KEY}|{settings.ADMIN_PASSWORD or ''}".encode()
    return hmac.new(key, f"decor-job-venue:{mid}".encode(), hashlib.sha256).hexdigest()[:24]


def venue_photo_url(mid: int) -> str:
    return f"{_api_base()}/api/decor-job/venue-photo/{mid}/{_venue_sig(mid)}"


MAX_VENUE_MEDIA = 30
_TAG_LABELS = None


def _tag_label(tags: list) -> str:
    global _TAG_LABELS
    if _TAG_LABELS is None:
        try:
            from routers.venue_info import TAGS, RECCE_TAGS
            _TAG_LABELS = dict(TAGS + RECCE_TAGS)
        except Exception:
            _TAG_LABELS = {}
    order = [k for k, _ in DECOR_AREA_TAGS]
    tags = sorted(tags, key=lambda x: order.index(x) if x in order else 99)
    return " · ".join(_TAG_LABELS.get(x, x) for x in tags[:2])


async def _venue_media_all(lead_id: int) -> List[dict]:
    """Every photo / video from this party's venue form and the linked (final)
    venue, decor-area ones first. The team ticks which ones the decorator gets."""
    try:
        rows = await database.fetch_all(
            """SELECT id, kind, tags, caption, lead_id FROM venue_media
               WHERE lead_id = :id
                  OR venue_id IN (SELECT venue_id FROM lead_venues WHERE lead_id = :id AND status = 'final')
                  OR lead_id IN (SELECT lead_id FROM lead_venues WHERE status = 'final' AND venue_id IN
                                 (SELECT venue_id FROM lead_venues WHERE lead_id = :id AND status = 'final'))
               ORDER BY (tags ?| CAST(:tags AS TEXT[])) DESC, (lead_id = :id) DESC NULLS LAST, created_at""",
            values={"id": lead_id, "tags": [k for k, _ in DECOR_AREA_TAGS]})
    except Exception:
        logger.exception(f"Decor job card #{lead_id}: couldn't read the venue photos")
        return []
    decor = {k for k, _ in DECOR_AREA_TAGS}
    out = []
    for r in rows[:MAX_VENUE_MEDIA]:
        tags = _j(r["tags"], []) or []
        cap = _s(r["caption"], 60)
        lab = _tag_label(tags) or ("Video" if r["kind"] == "video" else "Venue photo")
        out.append({"id": r["id"], "type": "video" if r["kind"] == "video" else "photo", "url": venue_photo_url(r["id"]),
                    "label": lab + (f" · {cap}" if cap else ""), "decor": bool(decor & set(tags)),
                    "this_party": r["lead_id"] == lead_id})
    return out


async def _floor_plans(lead_id: int) -> List[dict]:
    """This party's floor map (venue form / recce) + plans saved on the venue."""
    out = []
    try:
        from routers.venue_info import linked_venue, venue_plans
        r = await database.fetch_one("SELECT answers FROM venue_info WHERE lead_id = :id", values={"id": lead_id})
        fm = (_j(r["answers"], {}) or {}).get("floor_map") if r else None
        if fm:
            out.append({"key": "party", "name": "This party's floor plan", "map": fm if isinstance(fm, str) else json.dumps(fm)})
        v = await linked_venue(lead_id)
        for i, p in enumerate(venue_plans(v)[:10] if v else []):
            if p.get("lead_id") == lead_id and fm:
                continue
            out.append({"key": f"venue-{i}", "name": _s(p.get("name"), 60) or f"Venue plan {i + 1}", "map": p["map"]})
    except Exception:
        logger.exception(f"Decor job card #{lead_id}: couldn't read the floor plans")
    return out


async def _venue_decor_photos(lead_id: int) -> List[dict]:
    try:
        rows = await database.fetch_all(
            """SELECT id, tags, caption FROM venue_media
               WHERE kind = 'image' AND tags ?| CAST(:tags AS TEXT[])
                 AND (lead_id = :id OR venue_id IN (SELECT venue_id FROM lead_venues
                                                    WHERE lead_id = :id AND status = 'final'))
               ORDER BY (lead_id = :id) DESC NULLS LAST, created_at""",
            values={"id": lead_id, "tags": [k for k, _ in DECOR_AREA_TAGS]})
    except Exception:
        logger.exception(f"Decor job card #{lead_id}: couldn't read the venue's decor-area photos")
        return []
    order = {k: i for i, (k, _) in enumerate(DECOR_AREA_TAGS)}
    label = dict(DECOR_AREA_TAGS)
    out = []
    for r in rows:
        tags = [t for t in _j(r["tags"], []) if t in label]
        if not tags:
            continue
        first = min(tags, key=lambda t: order[t])
        cap = _s(r["caption"], 60)
        out.append((order[first], {"url": venue_photo_url(r["id"]), "label": label[first] + (f" · {cap}" if cap else ""),
                                   "kind": "venue"}))
    out.sort(key=lambda x: x[0])
    return [p for _, p in out][:MAX_VENUE_PHOTOS]


def _spec_has(auto: dict, needle: str) -> bool:
    return any(needle.lower() in str(x).lower() for x in auto.get("spec") or [])


def _addon(auto: dict, *names: str) -> bool:
    return any(a.lower() == n.lower() for a in auto.get("addons") or [] for n in names)


def _slug(label: str, taken: set) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:30] or "photo"
    k, i = base, 2
    while k in taken:
        k, i = f"{base}-{i}", i + 1
    taken.add(k)
    return k


def default_data(auto: dict, decor_row: Optional[dict] = None) -> dict:
    """First-time card, pre-filled from the booking."""
    welcome_both = _addon(auto, "Welcome Arch + Welcome Board")
    board = welcome_both or _addon(auto, "Welcome Board") or _spec_has(auto, "Welcome Decor: Welcome board")
    arch = welcome_both or _addon(auto, "Welcome Arch")
    cake = _addon(auto, "Cake Table") or _spec_has(auto, "Cake Table: Included")
    age_light = _addon(auto, "Age Light") or _spec_has(auto, "age light")
    cutouts = _addon(auto, "Cutouts") or (_spec_has(auto, "Cutouts:") and not _spec_has(auto, "Cutouts: Not"))
    panels = _spec_has(auto, "Panels:") and not _spec_has(auto, "Panels: NA")
    known = {"welcome arch + welcome board", "welcome board", "welcome arch", "cake table", "age light", "cutouts"}
    custom = [a for a in auto.get("addons") or [] if a.lower() not in known]

    comps = [
        {"key": "main", "label": "Main decor (backdrop)", "on": True, "qty": "", "notes": "As per decor picture", "by": "Decorator"},
        {"key": "poster", "label": "Welcome poster", "on": True, "qty": "1", "notes": "", "by": "Wondershop"},
        {"key": "bunches", "label": "Balloon bunches", "on": True, "qty": "", "notes": "", "by": "Decorator"},
        {"key": "board", "label": "Welcome board", "on": board, "qty": "1" if board else "", "notes": "", "by": "Decorator" if board else ""},
        {"key": "arch", "label": "Welcome arch", "on": arch, "qty": "1" if arch else "", "notes": "", "by": "Decorator" if arch else ""},
    ]
    taken = {c["key"] for c in comps}
    for c in custom:
        comps.append({"key": _slug(c, taken), "label": c, "on": True, "qty": "", "notes": "", "by": ""})

    parts = [p.strip() for x in auto.get("spec") or [] for p in str(x).split(" · ")]
    count = next((p.split(":", 1)[1].strip() for p in parts if p.lower().startswith("balloons:")), "")
    cols = next((p.split(":", 1)[1].strip() for p in parts if p.lower().startswith("balloon colours:")), "")
    balloons = ", ".join(x for x in [f"{count} balloons" if count else "",
                                     (f"{cols.lower()} colours" if cols.lower().startswith("up to") else cols) if cols else ""] if x)
    ours = (["Flex"] if panels else []) + (["Cutouts"] if cutouts else []) + ["Welcome poster"]

    taken = set()
    photos = [{"slot": _slug("Full decor", taken), "label": "Full decor", "hint": "Stand back, take the whole setup"},
              {"slot": _slug("Backdrop close-up", taken), "label": "Backdrop close-up", "hint": "Flex and cutouts clearly visible"}]
    for c in comps[1:]:
        if c["on"]:
            photos.append({"slot": _slug(c["label"], taken), "label": c["label"], "hint": ""})
    if cake:
        photos.append({"slot": _slug("Cake table", taken), "label": "Cake table", "hint": "Front view"})
    photos.append({"slot": _slug("Decor video", taken), "label": "Decor video", "hint": "Walk around slowly, 20–30 seconds",
                   "type": "video"})

    return {
        "colours": "", "ready_by": "", "floor": "", "venue_notes": "",
        "components": comps, "custom_requests": auto.get("decor_requests") or "",
        "child_name_needed": False, "child_name": "",
        "ours": ours, "pickup_location": "Wondershop office", "pickup_by": "",
        "stand": "", "balloons": balloons, "age_item": "Light" if age_light else "Foil balloon",
        "cake_table": "Yes" if cake else "No", "bring_other": "",
        "amount": (decor_row or {}).get("amount"), "coordinator_name": "", "coordinator_phone": "",
        "returns": [], "photos": photos,
    }


def clean_data(raw: dict) -> dict:
    """What the team typed, trimmed to known keys and sane sizes."""
    r = raw or {}
    comps = []
    for c in (r.get("components") or [])[:20]:
        if not isinstance(c, dict) or not _s(c.get("label"), 80):
            continue
        comps.append({"key": _s(c.get("key"), 40) or _slug(_s(c.get("label"), 80), {x["key"] for x in comps}),
                      "label": _s(c.get("label"), 80), "on": bool(c.get("on")),
                      "qty": _s(c.get("qty"), 40), "notes": _s(c.get("notes"), 200),
                      "by": _s(c.get("by"), 60)})   # who gets / brings it (2026-12-05)
    taken, photos = set(), []
    for p in (r.get("photos") or [])[:15]:
        if not isinstance(p, dict) or not _s(p.get("label"), 60):
            continue
        slot = re.sub(r"[^a-z0-9-]", "", _s(p.get("slot"), 40).lower())
        if not slot or slot in taken:
            slot = _slug(_s(p.get("label"), 60), taken)
        taken.add(slot)
        photos.append({"slot": slot, "label": _s(p.get("label"), 60), "hint": _s(p.get("hint"), 80), "type": _box_type(p)})
    rets = [{"item": _s(x.get("item"), 80), "qty": _s(x.get("qty"), 20)}
            for x in (r.get("returns") or [])[:15] if isinstance(x, dict) and _s(x.get("item"), 80)]
    amt = r.get("amount")
    try:
        amt = None if amt in (None, "") else round(float(str(amt).replace(",", "").replace("₹", "")), 2)
    except ValueError:
        amt = None
    return {
        "colours": _s(r.get("colours"), 120), "ready_by": _s(r.get("ready_by"), 20),
        "floor": _s(r.get("floor"), 120), "venue_notes": _s(r.get("venue_notes"), 500),
        "components": comps, "custom_requests": _s(r.get("custom_requests"), 800),
        "child_name_needed": bool(r.get("child_name_needed")), "child_name": _s(r.get("child_name"), 60),
        "ours": [_s(x, 60) for x in (r.get("ours") or [])[:15] if _s(x, 60)],
        "pickup_location": _s(r.get("pickup_location"), 200), "pickup_by": _s(r.get("pickup_by"), 60),
        "stand": _s(r.get("stand"), 80), "balloons": _s(r.get("balloons"), 200),
        "age_item": _s(r.get("age_item"), 40), "cake_table": _s(r.get("cake_table"), 60),
        "bring_other": _s(r.get("bring_other"), 300), "amount": amt,
        "coordinator_name": _s(r.get("coordinator_name"), 60), "coordinator_phone": _s(r.get("coordinator_phone"), 20),
        "returns": rets, "photos": photos,
        "hide_pics": [_s(x, 500) for x in (r.get("hide_pics") or [])[:10] if _s(x, 500)],
        # Volunteers block (2026-12-02): reporting time + team lead for the volunteer WhatsApp
        "compare_pick": _s(r.get("compare_pick"), 40),   # photo used for the mockup compare (2026-12-05)
        "vol_report": _s(r.get("vol_report"), 20), "vol_lead": _s(r.get("vol_lead"), 60),
        "vol_lead_phone": _s(r.get("vol_lead_phone"), 20),
        "outdoor": None if r.get("outdoor") is None else bool(r.get("outdoor")), "vol_duty": _s(r.get("vol_duty"), 60),
        # Venue photos / floor plans ticked for the decorator (None = never picked)
        "venue_pick": None if r.get("venue_pick") is None else
                      [int(x) for x in (r.get("venue_pick") or [])[:MAX_VENUE_MEDIA] if str(x).isdigit()],
        "plan_pick": None if r.get("plan_pick") is None else
                     [_s(x, 20) for x in (r.get("plan_pick") or [])[:11] if _s(x, 20)],
    }


# ─── what the decorator sees ──────────────────────────────────────────────

def _inr(v) -> str:
    """6500 -> '₹6,500'; 123456 -> '₹1,23,456'."""
    try:
        n = int(round(float(v)))
    except (TypeError, ValueError):
        return ""
    t = str(abs(n))
    if len(t) > 3:
        t = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", t[:-3]) + "," + t[-3:]
    return ("-" if n < 0 else "") + "₹" + t


def title_of(auto: dict, data: dict) -> str:
    ready = fmt_time(data.get("ready_by") or ready_default(auto.get("event_time")))
    bits = [fmt_date(auto.get("event_date")) if auto.get("event_date") else "", auto.get("area") or "",
            " ".join(x for x in [auto.get("package") or "Decor", ready] if x)]
    return " | ".join(b for b in bits if b)


def view_of(card: dict, photos: List[dict]) -> dict:
    """Decorator-facing view. No client name/phone; the child's name only
    inside the name request when the team ticked it."""
    a, dt = card["auto"], card["data"]
    done = {p["slot"]: p for p in photos if p["kind"] == "done"}
    hidden = set(dt.get("hide_pics") or [])
    shown = [p for p in a.get("pictures") or [] if p.get("url") not in hidden]
    pics = [p for p in shown if p.get("kind") != "venue"] + [
        {"url": _img_url(p["token"]), "label": "Reference"} for p in photos if p["kind"] == "ref"]
    if "venue_media" in a:
        # Ticked on the job card; never saved = the decor-area photos (as before)
        pick = dt.get("venue_pick")
        if pick is None:
            pick = [m["id"] for m in a["venue_media"] if m.get("decor") and m.get("type") == "photo"][:MAX_VENUE_PHOTOS]
        pick = set(pick)
        venue_pics = [{"url": m["url"], "label": m["label"], "type": m.get("type", "photo"), "kind": "venue"}
                      for m in a["venue_media"] if m["id"] in pick]
    else:   # cards saved before 2026-12-02
        venue_pics = [p for p in shown if p.get("kind") == "venue"]
    plans = a.get("floor_plans") or []
    ppick = dt.get("plan_pick")
    if ppick is None:
        ppick = [p["key"] for p in plans if p["key"] == "party"]
    floor_plans = [{"name": p["name"], "map": p["map"]} for p in plans if p["key"] in set(ppick)]
    # Place of decor + floor plan uploaded by the team (2026-12-02, per Shruti)
    place = sorted([p for p in photos if p["kind"] == "place"], key=lambda p: (p["slot"] == "floor-plan", p["slot"]))
    venue_pics += [{"url": _img_url(p["token"]), "kind": "venue",
                    "label": "Floor plan" if p["slot"] == "floor-plan" else "Place of decor",
                    "type": "video" if str(p.get("image_type") or "").startswith("video/") else "photo"} for p in place]
    bring = []
    if dt.get("stand"):
        bring.append(f"Stand: {dt['stand']}")
    if dt.get("balloons"):
        bring.append(f"Balloons: {dt['balloons']}")
    age = a.get("age")
    if dt.get("age_item") and dt["age_item"] != "Not needed":
        bring.append(f"Age \"{age}\" {dt['age_item'].lower()}" if age else f"Age {dt['age_item'].lower()}")
    cake = dt.get("cake_table") or "No"
    if cake != "No":
        bring.append("Cake table" if cake == "Yes" else f"Cake table ({cake})")
    if dt.get("bring_other"):
        bring.append(dt["bring_other"])
    name_req = ""
    if dt.get("child_name_needed"):
        nm = dt.get("child_name") or a.get("child_name") or ""
        name_req = f"Child's name: {nm.upper()}" if nm else ""
    return {
        "title": title_of(a, dt),
        "date": fmt_date(a.get("event_date")) if a.get("event_date") else "",
        "area": a.get("area") or "", "package": a.get("package") or "Decor",
        "age": age or "", "theme": a.get("theme") or "", "colours": dt.get("colours") or "",
        "times": {"handover": fmt_time(a.get("handover")), "ready": fmt_time(dt.get("ready_by") or ready_default(a.get("event_time"))),
                  "packup": fmt_time(a.get("packup")), "packup_strict": bool(a.get("packup_strict"))},
        "venue": a.get("venue") or "", "floor": dt.get("floor") or "", "venue_notes": dt.get("venue_notes") or "",
        "maps": a.get("maps") or "",
        "pictures": pics, "venue_photos": venue_pics, "floor_plans": floor_plans,
        "components": [{"label": c["label"], "qty": c.get("qty") or "", "notes": c.get("notes") or "", "by": c.get("by") or ""}
                       for c in dt.get("components") or [] if c.get("on")],
        "custom_requests": dt.get("custom_requests") or a.get("decor_requests") or "", "name_request": name_req,
        "outdoor": (bool(a.get("outdoor")) or bool(re.search(r"outdoor|terrace|garden|lawn|open[- ]air|poolside", dt.get("floor") or "", re.I)))
                   if dt.get("outdoor") is None else bool(dt.get("outdoor")),
        "bring": bring, "ours": dt.get("ours") or [],
        "pickup_location": dt.get("pickup_location") or "", "pickup_by": dt.get("pickup_by") or "",
        "returns": dt.get("returns") or [],
        "amount": _inr(dt.get("amount")) if dt.get("amount") is not None else "",
        "coordinator_name": dt.get("coordinator_name") or "", "coordinator_phone": dt.get("coordinator_phone") or "",
        "photos": [{"slot": p["slot"], "label": p["label"], "hint": p.get("hint") or "", "type": _box_type(p),
                    "url": _img_url(done[p["slot"]]["token"]) if p["slot"] in done else None}
                   for p in dt.get("photos") or []],
        "approved": bool(card.get("approved_at")),
    }


def message_of(v: dict, link: str) -> str:
    """The short WhatsApp text the team copy-pastes (with the image)."""
    t = v["times"]
    L = [f"*{v['title']}*"]
    sub = " · ".join(x for x in [f"Age {v['age']}" if v["age"] else "", v["theme"]] if x)
    if sub:
        L.append(sub)
    L.append("")
    if t["handover"]:
        L.append(f"Handover: {t['handover']}")
    if t["ready"]:
        L.append(f"*Ready by: {t['ready']}*")
    if t["packup"]:
        # strict packup (2026-12-05, per Shruti) — bold + warning
        L.append(f"*⚠️ Packup: {t['packup']} — STRICT, venue must be cleared by then*" if t.get("packup_strict")
                 else f"Packup: {t['packup']}")
    L.append("")
    venue = ", ".join(x for x in [v["venue"], v["floor"]] if x)
    if venue:
        L.append(f"Venue: {venue}")
    if v["maps"]:
        L.append(f"Map: {v['maps']}")
    if v.get("outdoor"):   # 2026-12-06, per Shruti
        L.append("*⚠️ OUTDOOR AREA — bring LONGER extension boards (power points may be far)*")
    # Every ticked item on the job card (2026-12-05, per Shruti — the Happy
    # Birthday LED light was only on the link and got missed).
    items = v.get("components") or []
    if items or v.get("colours"):
        L += ["", "*Decor items:*"]
        if v.get("colours"):
            L.append(f"Colours: {v['colours']}")
        for c in items:
            qty = (c.get("qty") or "").strip()
            notes = (c.get("notes") or "").strip()
            L.append(f"• {c['label']}" + (f" × {qty}" if qty else "") + (f" ({notes})" if notes else ""))
    if v.get("name_request"):
        L.append(v["name_request"])
    if v.get("custom_requests"):
        L += ["", f"*Client's special requests:* {v['custom_requests']}"]
    if v["bring"]:
        L += ["", "You bring: " + ", ".join(v["bring"])]
    if v["ours"]:
        pick = f"Pick up {', '.join(v['ours'])}"
        where = " ".join(x for x in [f"from {v['pickup_location']}" if v["pickup_location"] else "",
                                     f"before {v['pickup_by']}" if v["pickup_by"] else ""] if x)
        L.append(pick + (f" {where}" if where else ""))
    if v["returns"]:
        L.append("Give back after party: " + ", ".join(
            (f"{r['qty']} " if r.get("qty") else "") + r["item"] for r in v["returns"]))
    L.append("")
    if v["amount"]:
        L.append(f"Amount: {v['amount']}")
    if v["coordinator_name"] or v["coordinator_phone"]:
        L.append("Coordinator: " + " ".join(x for x in [v["coordinator_name"], v["coordinator_phone"]] if x))
    has_video = any(p.get("type") == "video" for p in v.get("photos") or [])
    L += ["", "Full details + send photos" + (" & video:" if has_video else ":"), link]
    out, prev = [], None
    for ln in L:   # no double blank lines
        if ln == "" and prev == "":
            continue
        out.append(ln)
        prev = ln
    return "\n".join(out).strip()


# ─── storage helpers ──────────────────────────────────────────────────────

def _card_dict(r) -> dict:
    d = dict(r)
    d["data"] = _j(d.get("data"), {})
    d["auto"] = _j(d.get("auto"), {})
    return d


async def _card_by_lead(lead_id: int) -> Optional[dict]:
    r = await database.fetch_one("SELECT * FROM decor_job_cards WHERE lead_id = :id", values={"id": lead_id})
    return _card_dict(r) if r else None


async def _card_by_token(token: str) -> Optional[dict]:
    if not token or len(token) < 16 or len(token) > 64:
        return None
    r = await database.fetch_one("SELECT * FROM decor_job_cards WHERE token = :t", values={"t": token})
    return _card_dict(r) if r else None


async def _photos(card_id: int) -> List[dict]:
    rows = await database.fetch_all(
        "SELECT id, kind, slot, token, image_type, size_bytes, source, uploaded_by, uploaded_at FROM decor_job_photos "
        "WHERE card_id = :c ORDER BY kind, uploaded_at", values={"c": card_id})
    return [dict(r) for r in rows]


async def _decor_partner_row(lead_id: int) -> Optional[dict]:
    """The Decor row from Partners & Expenses, if any — decorator + amount."""
    try:
        r = await database.fetch_one(
            "SELECT person_name, amount FROM event_team WHERE lead_id = :id AND role ILIKE 'decor%' "
            "ORDER BY sort_order, id LIMIT 1", values={"id": lead_id})
    except Exception:
        return None
    return {"partner": r["person_name"], "amount": float(r["amount"]) if r["amount"] is not None else None} if r else None


async def _store_photo(card: dict, kind: str, slot: str, raw: bytes, source: str, by: Optional[str]) -> dict:
    box = next((p for p in card["data"].get("photos") or [] if p.get("slot") == slot), None)
    from image_convert import to_jpeg_if_heic
    raw, _m = to_jpeg_if_heic(raw)   # iPhone HEIC -> JPEG (2026-12-09)
    mime = _sniff(raw)
    if kind == "done":
        want = _box_type(box)
    elif kind == "cmp":
        want = "photo"
    elif kind == "place" and slot != "floor-plan":   # place-of-decor: photo or video
        want = "video" if (mime or "").startswith("video/") else "photo"
    else:
        want = "photo"
    if want == "video":
        if not mime or not mime.startswith("video/"):
            raise HTTPException(status_code=400, detail="Please send a video (MP4 / MOV).")
        if len(raw) > MAX_VIDEO_BYTES:
            raise HTTPException(status_code=413, detail="That video is too long. Please record 30 seconds or less.")
    else:
        if not mime or not mime.startswith("image/"):
            raise HTTPException(status_code=400, detail="Please send a photo (JPG, PNG or WEBP).")
        if len(raw) > MAX_IMG_BYTES:
            raise HTTPException(status_code=413, detail="That photo is too large.")
    token = secrets.token_urlsafe(18)
    await database.execute(
        """INSERT INTO decor_job_photos (card_id, kind, slot, token, image, image_type, size_bytes, source, uploaded_by)
           VALUES (:c, :k, :s, :t, :img, :mt, :n, :src, :by)
           ON CONFLICT (card_id, kind, slot) DO UPDATE SET token = EXCLUDED.token, image = EXCLUDED.image,
               image_type = EXCLUDED.image_type, size_bytes = EXCLUDED.size_bytes, source = EXCLUDED.source,
               uploaded_by = EXCLUDED.uploaded_by, uploaded_at = NOW()""",
        values={"c": card["id"], "k": kind, "s": slot, "t": token, "img": raw, "mt": mime, "n": len(raw),
                "src": source, "by": (by or "")[:80] or None})
    return {"url": _img_url(token)}


async def _admin_payload(lead_id: int, pw: Optional[str]) -> dict:
    card = await _card_by_lead(lead_id)
    live = await _auto_from_booking(lead_id, pw)
    partner = await _decor_partner_row(lead_id)
    if not card:
        data = default_data(live, partner)
        return {"card": None, "auto": live, "data": data, "decorator": (partner or {}).get("partner") or "",
                "title": title_of(live, data), "photos": [], "partner_row": partner}
    photos = await _photos(card["id"])
    v = view_of(card, photos)
    link = link_for(card["token"])
    return {
        "card": {"id": card["id"], "link": link, "updated_at": _to_ist_str(card.get("updated_at")),
                 "updated_by": card.get("updated_by"), "copied_at": _to_ist_str(card.get("copied_at")),
                 "opened_at": _to_ist_str(card.get("opened_at")),
                 "approved_at": _to_ist_str(card.get("approved_at")), "approved_by": card.get("approved_by")},
        "auto": live, "sent_auto": card["auto"], "data": card["data"], "decorator": card.get("decorator") or "",
        "title": v["title"], "view": v, "message": message_of(v, link),
        "photos": [{"kind": p["kind"], "slot": p["slot"], "url": _img_url(p["token"]), "source": p["source"],
                    "type": "video" if str(p.get("image_type") or "").startswith("video/") else "photo",
                    "uploaded_by": p.get("uploaded_by"), "uploaded_at": _to_ist_str(p.get("uploaded_at"))}
                   for p in photos],
        "partner_row": partner,
        "comp_check": _j(card.get("comp_check"), None), "photo_check": _j(card.get("photo_check"), None),
        # booking changed since the card was saved -> the link still shows the old details
        "stale": any(str(live.get(k) or "") != str(card["auto"].get(k) or "")
                     for k in ("event_date", "event_time", "handover", "packup", "packup_strict", "venue", "maps", "age",
                               "theme", "package", "area"))
                 or [p.get("url") for p in live.get("pictures") or []] != [p.get("url") for p in card["auto"].get("pictures") or []],
    }


def _maybe_photo_check(card: dict, slot: str) -> None:
    """The full-decor photo (first photo box) just came in: AI compares it with
    our decor picture and emails Shruti any differences (2026-12-05)."""
    boxes = [b.get("slot") for b in (card["data"] or {}).get("photos") or [] if _box_type(b) != "video"]
    pick = ((card["data"] or {}).get("compare_pick") or "").strip()
    if slot == pick or (not pick and (slot == "full-decor" or (boxes and slot == boxes[0]))):
        try:
            from routers.decor_checks import kick_photo_check
            kick_photo_check(card["lead_id"])
        except Exception:
            logger.exception("Couldn't start the decor photo check")


# ─── admin endpoints ──────────────────────────────────────────────────────

class CardIn(BaseModel):
    decorator: Optional[str] = None
    data: dict = {}
    changed_by: Optional[str] = None


class ApproveIn(BaseModel):
    approved: bool = True
    by: Optional[str] = None


class RemoveIn(BaseModel):
    kind: str = "done"
    by: Optional[str] = None


@router.get("/admin/decor-job/{lead_id}")
async def admin_get(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    return await _admin_payload(lead_id, x_admin_password)


@router.post("/admin/decor-job/{lead_id}")
async def admin_save(lead_id: int, body: CardIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    live = await _auto_from_booking(lead_id, x_admin_password)
    data = clean_data(body.data)
    who = _s(body.changed_by, 80) or None
    card = await _card_by_lead(lead_id)
    old = (card or {}).get("data") or {}
    if card:
        await database.execute(
            """UPDATE decor_job_cards SET decorator = :dec, data = :data, auto = :auto,
               updated_at = NOW(), updated_by = :by WHERE id = :id""",
            values={"id": card["id"], "dec": _s(body.decorator, 120) or None, "data": json.dumps(data),
                    "auto": json.dumps(live), "by": who})
    else:
        await database.execute(
            """INSERT INTO decor_job_cards (lead_id, token, decorator, data, auto, created_by, updated_at, updated_by)
               VALUES (:lid, :tok, :dec, :data, :auto, :by, NOW(), :by)
               ON CONFLICT (lead_id) DO UPDATE SET decorator = EXCLUDED.decorator, data = EXCLUDED.data,
                   auto = EXCLUDED.auto, updated_at = NOW(), updated_by = EXCLUDED.updated_by""",
            values={"lid": lead_id, "tok": secrets.token_urlsafe(24), "dec": _s(body.decorator, 120) or None,
                    "data": json.dumps(data), "auto": json.dumps(live), "by": who})
    if any((old.get(k) or "") != (data.get(k) or "") for k in ("vol_report", "vol_lead", "vol_lead_phone")):
        try:   # reporting time / coordinator on the team's calendar invites (2026-12-04)
            from routers.event_team import schedule_refresh
            schedule_refresh(lead_id)
        except Exception:
            logger.exception(f"Decor job card #{lead_id}: couldn't refresh the invites")
    return await _admin_payload(lead_id, x_admin_password)


@router.post("/admin/decor-job/{lead_id}/copied")
async def admin_copied(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    await database.execute("UPDATE decor_job_cards SET copied_at = NOW() WHERE lead_id = :id", values={"id": lead_id})
    return {"ok": True}


@router.post("/admin/decor-job/{lead_id}/photo/{slot}")
async def admin_upload(lead_id: int, slot: str, image: UploadFile = File(...), kind: str = Form("done"),
                       uploaded_by: Optional[str] = Form(None), x_admin_password: Optional[str] = Header(None)):
    """The team adds a completion photo that came on WhatsApp (kind=done),
    or an extra decor reference picture (kind=ref, slot ref-1 / ref-2 / ref-3),
    or the place of decor (kind=place, slot place-1..3: photo or video; floor-plan: photo)."""
    _require_admin(x_admin_password)
    card = await _card_by_lead(lead_id)
    if not card:
        raise HTTPException(status_code=400, detail="Save the job card first.")
    kind = kind if kind in ("ref", "place", "cmp") else "done"
    slot = re.sub(r"[^a-z0-9-]", "", slot.lower())[:40]
    if kind == "cmp":   # our own photo at the venue, for the mockup compare (2026-12-05)
        slot = "compare"
        await _store_photo(card, "cmp", slot, await image.read(), "team", uploaded_by)
        data = dict(card["data"] or {}, compare_pick="team")
        await database.execute("UPDATE decor_job_cards SET data = CAST(:d AS JSONB) WHERE id = :id",
                               values={"d": json.dumps(data), "id": card["id"]})
        try:
            from routers.decor_checks import kick_photo_check
            kick_photo_check(lead_id)
        except Exception:
            logger.exception("Couldn't start the decor photo check")
        return await _admin_payload(lead_id, x_admin_password)
    if kind == "place":
        if slot not in ("place-1", "place-2", "place-3", "floor-plan"):
            raise HTTPException(status_code=400, detail="Up to 3 place photos / videos and 1 floor plan.")
    elif kind == "ref":
        if slot not in ("ref-1", "ref-2", "ref-3"):
            raise HTTPException(status_code=400, detail="Up to 3 extra reference pictures.")
    elif slot not in {p["slot"] for p in card["data"].get("photos") or []}:
        raise HTTPException(status_code=400, detail="That photo box isn't on the job card.")
    await _store_photo(card, kind, slot, await image.read(), "team", uploaded_by)
    if kind == "done":
        _maybe_photo_check(card, slot)
    return await _admin_payload(lead_id, x_admin_password)


@router.post("/admin/decor-job/{lead_id}/photo/{slot}/remove")
async def admin_remove_photo(lead_id: int, slot: str, body: RemoveIn, x_admin_password: Optional[str] = Header(None)):
    """Ask for a re-take (the box is empty again on the decorator's link), or
    drop an extra reference picture."""
    _require_admin(x_admin_password)
    card = await _card_by_lead(lead_id)
    if not card:
        raise HTTPException(status_code=404, detail="No job card yet.")
    await database.execute(
        "DELETE FROM decor_job_photos WHERE card_id = :c AND kind = :k AND slot = :s",
        values={"c": card["id"], "k": body.kind if body.kind in ("ref", "place", "cmp") else "done", "s": slot})
    if body.kind not in ("ref", "place", "cmp") and card.get("approved_at"):
        await database.execute("UPDATE decor_job_cards SET approved_at = NULL, approved_by = NULL WHERE id = :id",
                               values={"id": card["id"]})
    return await _admin_payload(lead_id, x_admin_password)


class PickIn(BaseModel):
    slot: str = ""


@router.post("/admin/decor-job/{lead_id}/compare-pick")
async def admin_compare_pick(lead_id: int, body: PickIn, x_admin_password: Optional[str] = Header(None)):
    """Which photo to compare with the mockup: a decorator photo box, 'team'
    (our own upload) or '' (automatic: the full decor photo). Re-runs the AI."""
    _require_admin(x_admin_password)
    card = await _card_by_lead(lead_id)
    if not card:
        raise HTTPException(status_code=404, detail="No job card yet.")
    slot = re.sub(r"[^a-z0-9-]", "", (body.slot or "").lower())[:40]
    data = dict(card["data"] or {}, compare_pick=slot)
    await database.execute("UPDATE decor_job_cards SET data = CAST(:d AS JSONB) WHERE id = :id",
                           values={"d": json.dumps(data), "id": card["id"]})
    try:
        from routers.decor_checks import kick_photo_check
        kick_photo_check(lead_id)
    except Exception:
        logger.exception("Couldn't start the decor photo check")
    return await _admin_payload(lead_id, x_admin_password)


@router.post("/admin/decor-job/{lead_id}/approve")
async def admin_approve(lead_id: int, body: ApproveIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    card = await _card_by_lead(lead_id)
    if not card:
        raise HTTPException(status_code=404, detail="No job card yet.")
    if body.approved:
        await database.execute("UPDATE decor_job_cards SET approved_at = NOW(), approved_by = :by WHERE id = :id",
                               values={"id": card["id"], "by": _s(body.by, 80) or None})
    else:
        await database.execute("UPDATE decor_job_cards SET approved_at = NULL, approved_by = NULL WHERE id = :id",
                               values={"id": card["id"]})
    return await _admin_payload(lead_id, x_admin_password)


class RatingIn(BaseModel):
    rating: Optional[int] = None      # 1–5 stars; None clears it
    comment: Optional[str] = ""
    by: Optional[str] = None


@router.post("/admin/decor-job/{lead_id}/rating")
async def admin_rating(lead_id: int, body: RatingIn, x_admin_password: Optional[str] = Header(None)):
    """Stars + comment on the decor (2026-12-06, per Shruti) — team only."""
    _require_admin(x_admin_password)
    card = await _card_by_lead(lead_id)
    if not card:
        raise HTTPException(status_code=404, detail="No job card yet.")
    if body.rating is not None and not 1 <= body.rating <= 5:
        raise HTTPException(status_code=400, detail="Rating is 1 to 5 stars.")
    await database.execute(
        "UPDATE decor_job_cards SET rating = :r, rating_comment = :c, rated_by = :by, rated_at = NOW() WHERE id = :id",
        values={"id": card["id"], "r": body.rating, "c": _s(body.comment, 1000) or None, "by": _s(body.by, 80) or None})
    return {"success": True, "rating": body.rating, "rating_comment": _s(body.comment, 1000)}


# ─── decorator's link (no login — the token is the access) ────────────────

@router.get("/decor-job/img/{token}")
async def public_img(token: str, request: Request):
    if not token or len(token) > 64:
        raise HTTPException(status_code=404, detail="Not found.")
    r = await database.fetch_one("SELECT image, image_type FROM decor_job_photos WHERE token = :t", values={"t": token})
    if not r:
        raise HTTPException(status_code=404, detail="Not found.")
    if str(r["image_type"]).startswith("video/"):   # Safari needs byte ranges to play a video
        from routers.venue_info import _range_response
        return _range_response(bytes(r["image"]), r["image_type"], request.headers.get("range"))
    return Response(content=bytes(r["image"]), media_type=r["image_type"],
                    headers={"Cache-Control": "public, max-age=604800"})


@router.get("/decor-job/venue-photo/{mid}/{sig}")
async def public_venue_photo(mid: int, sig: str, request: Request):
    import hmac
    if not hmac.compare_digest(sig, _venue_sig(mid)):
        raise HTTPException(status_code=404, detail="Not found.")
    r = await database.fetch_one("SELECT data, mime, kind FROM venue_media WHERE id = :m", values={"m": mid})
    if not r:
        raise HTTPException(status_code=404, detail="Not found.")
    if r["kind"] == "video":   # Safari needs byte ranges to play a video
        from routers.venue_info import _range_response
        return _range_response(bytes(r["data"]), r["mime"], request.headers.get("range"))
    return Response(content=bytes(r["data"]), media_type=r["mime"], headers={"Cache-Control": "public, max-age=86400"})


@router.get("/decor-job/{token}")
async def public_view(token: str):
    card = await _card_by_token(token)
    if not card:
        raise HTTPException(status_code=404, detail="This link is not valid.")
    if not card.get("opened_at"):
        await database.execute("UPDATE decor_job_cards SET opened_at = NOW() WHERE id = :id", values={"id": card["id"]})
    return view_of(card, await _photos(card["id"]))


@router.post("/decor-job/{token}/photo/{slot}")
async def public_upload(token: str, slot: str, image: UploadFile = File(...)):
    card = await _card_by_token(token)
    if not card:
        raise HTTPException(status_code=404, detail="This link is not valid.")
    if card.get("approved_at"):
        raise HTTPException(status_code=409, detail="Photos are already approved. Please call the coordinator.")
    if slot not in {p["slot"] for p in card["data"].get("photos") or []}:
        raise HTTPException(status_code=400, detail="Please refresh the page.")
    out = await _store_photo(card, "done", slot, await image.read(), "decorator", card.get("decorator"))
    _maybe_photo_check(card, slot)
    return out
