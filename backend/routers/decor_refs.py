"""
Decor reference images — 2026-10-06, per Shruti:
"give an option to upload a reference image for the decor in the sales &
booking panels for a booking. during upload, ask if this reference image can
be displayed on the website as well. if the user checks that box, then ask
for more inputs like the theme, category (classic/premium/signature/luxury),
cost, age, gender. Use this image in the pdf and email that goes for this
lead/booking."

Storage: decor_reference_images (migration 041), image as BYTEA like the spy
invite. One image per lead is "current" (is_current) — that's the one the
quotation PDF and the booking emails show for the decor. A photo marked
show_on_website appears on Build-a-Birthday's decor step straight away
(Shruti: live immediately, no approval step), priced at its own cost.

Admin/sales (X-Admin-Password; sales allowed via security.SALES_ALLOWED):
  GET    /api/admin/decor-refs/{lead_id}            current image's details
  POST   /api/admin/decor-refs/{lead_id}            upload (multipart)
  POST   /api/admin/decor-refs/item/{id}            edit website details (JSON)
  POST   /api/admin/decor-refs/item/{id}/remove     drop from lead + website
Public (no password):
  GET    /api/decor-refs/public/img/{token}         the image (emails, website)
  GET    /api/decor-refs/public/website             items for Build-a-Birthday
"""
import logging
import os
import secrets
from typing import Optional

from fastapi import APIRouter, File, Form, Header, HTTPException, Response, UploadFile
from pydantic import BaseModel

from database import database
from routers.admin import _require_admin

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_FILE_BYTES = 8 * 1024 * 1024 - 64 * 1024   # just under security.MAX_BODY_BYTES
TIERS = ("Classic", "Premium", "Luxury", "Signature")
GENDERS = ("Girl", "Boy", "Both")
AGE_GROUPS = ("1-3", "3-5", "3-8", "6-8", "6-12", "8-12", "1-12")
# Where this API is served from — image URLs in emails / on the website
# point here (the site itself is static on GitHub Pages).
PUBLIC_API_BASE = os.getenv("PUBLIC_API_BASE", "https://wondershop-website-production.up.railway.app").rstrip("/")


def public_image_url(token: str) -> str:
    return f"{PUBLIC_API_BASE}/api/decor-refs/public/img/{token}"


def _sniff(raw: bytes) -> Optional[str]:
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _clean_meta(show: bool, theme, tier, cost, age_group, gender) -> dict:
    """Website details are required only when the photo goes on the website."""
    theme = (theme or "").strip() or None
    tier = (tier or "").strip() or None
    age_group = (age_group or "").strip() or None
    gender = (gender or "").strip() or None
    try:
        cost = None if cost in (None, "") else round(float(cost), 2)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Cost must be a number.")
    if tier and tier not in TIERS:
        raise HTTPException(status_code=400, detail=f"Category must be one of {', '.join(TIERS)}.")
    if gender and gender not in GENDERS:
        raise HTTPException(status_code=400, detail=f"Gender must be one of {', '.join(GENDERS)}.")
    if age_group and age_group not in AGE_GROUPS:
        raise HTTPException(status_code=400, detail=f"Age must be one of {', '.join(AGE_GROUPS)}.")
    if show:
        missing = [n for n, v in (("theme", theme), ("category", tier), ("cost", cost),
                                  ("age", age_group), ("gender", gender)) if v in (None, "")]
        if missing:
            raise HTTPException(status_code=400,
                                detail="To show it on the website, please fill in: " + ", ".join(missing) + ".")
        if cost <= 0:
            raise HTTPException(status_code=400, detail="Cost must be more than ₹0.")
    return {"theme": theme, "tier": tier, "cost": cost, "age_group": age_group, "gender": gender}


def _row_out(r) -> dict:
    return {
        "id": r["id"], "lead_id": r["lead_id"], "image_url": public_image_url(r["public_token"]),
        "image_name": r["image_name"], "show_on_website": bool(r["show_on_website"]),
        "theme": r["theme"], "tier": r["tier"],
        "cost": float(r["cost"]) if r["cost"] is not None else None,
        "age_group": r["age_group"], "gender": r["gender"],
        "uploaded_by": r["uploaded_by"],
        "created_at": r["created_at"].isoformat() if r["created_at"] else None,
    }


_META_COLS = ("id, lead_id, public_token, image_name, show_on_website, theme, tier, cost, "
              "age_group, gender, uploaded_by, created_at")


async def current_for_lead(lead_id: int, with_image: bool = False) -> Optional[dict]:
    """The lead's current reference image (dict incl. image_url; plus
    "image"/"image_type" bytes when with_image), or None. Never raises —
    callers are PDFs/emails, which go on without it (e.g. before migration 041)."""
    try:
        cols = _META_COLS + (", image, image_type" if with_image else "")
        r = await database.fetch_one(
            f"SELECT {cols} FROM decor_reference_images WHERE lead_id = :id AND is_current "
            "ORDER BY created_at DESC LIMIT 1", values={"id": lead_id})
    except Exception:
        logger.exception(f"Lead #{lead_id}: couldn't read the decor reference image (run migration 041?)")
        return None
    if not r:
        return None
    out = _row_out(r)
    if with_image:
        out["image"] = bytes(r["image"])
        out["image_type"] = r["image_type"]
    return out


async def item_with_image(item_id: int) -> Optional[dict]:
    """A website decor design (Build-a-Birthday id 'ref-<id>') with its image
    bytes — for the PDF of a booking that picked it on the website."""
    try:
        r = await database.fetch_one(
            f"SELECT {_META_COLS}, image, image_type FROM decor_reference_images WHERE id = :id",
            values={"id": item_id})
    except Exception:
        return None
    if not r:
        return None
    out = _row_out(r)
    out["image"] = bytes(r["image"])
    return out


@router.get("/admin/decor-refs/{lead_id}")
async def get_ref(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    from catalogue_data import THEMES, THEME_PREFERENCE_NAMES
    themes = sorted({t["n"] for t in THEMES if not t.get("variantOf")} | set(THEME_PREFERENCE_NAMES or []))
    return {"current": await current_for_lead(lead_id), "tiers": TIERS, "genders": GENDERS,
            "age_groups": AGE_GROUPS, "themes": themes}


@router.post("/admin/decor-refs/{lead_id}")
async def upload_ref(
    lead_id: int,
    image: UploadFile = File(...),
    show_on_website: bool = Form(False),
    theme: Optional[str] = Form(None),
    tier: Optional[str] = Form(None),
    cost: Optional[str] = Form(None),
    age_group: Optional[str] = Form(None),
    gender: Optional[str] = Form(None),
    uploaded_by: Optional[str] = Form(None),
    x_admin_password: Optional[str] = Header(None),
):
    _require_admin(x_admin_password)
    if not await database.fetch_one("SELECT lead_id FROM leads WHERE lead_id = :id", values={"id": lead_id}):
        raise HTTPException(status_code=404, detail="No lead/booking with that number.")
    raw = await image.read(MAX_FILE_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="No image was received — please choose a file and try again.")
    if len(raw) > MAX_FILE_BYTES:
        raise HTTPException(status_code=400, detail="That image is too large — please keep it under 7 MB.")
    from image_convert import to_jpeg_if_heic
    raw, _m = to_jpeg_if_heic(raw)   # iPhone HEIC -> JPEG (2026-12-09)
    kind = _sniff(raw)
    if not kind:
        raise HTTPException(status_code=400, detail="Please upload a JPG, PNG or WEBP image.")
    meta = _clean_meta(show_on_website, theme, tier, cost, age_group, gender)
    async with database.transaction():
        # The new photo replaces the lead's current one for its quotation /
        # emails; an older photo already on the website stays there.
        await database.execute(
            "UPDATE decor_reference_images SET is_current = FALSE, updated_at = NOW() "
            "WHERE lead_id = :id AND is_current", values={"id": lead_id})
        new_row = await database.fetch_one(
            """INSERT INTO decor_reference_images
                 (lead_id, public_token, image, image_type, image_name, show_on_website,
                  theme, tier, cost, age_group, gender, uploaded_by)
               VALUES (:lead_id, :tok, :img, :type, :name, :show,
                       :theme, :tier, :cost, :age_group, :gender, :by)
               RETURNING id""",
            values={"lead_id": lead_id, "tok": secrets.token_urlsafe(18), "img": raw, "type": kind,
                    "name": (image.filename or "")[:200] or None, "show": bool(show_on_website),
                    "by": (uploaded_by or "").strip()[:80] or None, **meta})
        new_id = new_row["id"]
    logger.info(f"Lead #{lead_id}: decor reference image #{new_id} uploaded (website={bool(show_on_website)})")
    return {"success": True, "current": await current_for_lead(lead_id)}


class RefEdit(BaseModel):
    show_on_website: bool = False
    theme: Optional[str] = None
    tier: Optional[str] = None
    cost: Optional[float] = None
    age_group: Optional[str] = None
    gender: Optional[str] = None


@router.post("/admin/decor-refs/item/{item_id}")
async def edit_ref(item_id: int, body: RefEdit, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    meta = _clean_meta(body.show_on_website, body.theme, body.tier, body.cost, body.age_group, body.gender)
    r = await database.fetch_one(
        """UPDATE decor_reference_images
           SET show_on_website = :show, theme = :theme, tier = :tier, cost = :cost,
               age_group = :age_group, gender = :gender, updated_at = NOW()
           WHERE id = :id RETURNING lead_id""",
        values={"id": item_id, "show": body.show_on_website, **meta})
    if not r:
        raise HTTPException(status_code=404, detail="That image no longer exists.")
    return {"success": True, "current": await current_for_lead(r["lead_id"]) if r["lead_id"] else None}


@router.post("/admin/decor-refs/item/{item_id}/remove")
async def remove_ref(item_id: int, x_admin_password: Optional[str] = Header(None)):
    """Takes the photo off its lead (quotation/emails) AND off the website.
    The row is kept (not deleted) so an email already sent still shows it."""
    _require_admin(x_admin_password)
    r = await database.fetch_one(
        "UPDATE decor_reference_images SET is_current = FALSE, show_on_website = FALSE, updated_at = NOW() "
        "WHERE id = :id RETURNING lead_id", values={"id": item_id})
    if not r:
        raise HTTPException(status_code=404, detail="That image no longer exists.")
    return {"success": True}


@router.get("/decor-refs/public/img/{token}")
async def public_image(token: str):
    r = await database.fetch_one(
        "SELECT image, image_type FROM decor_reference_images WHERE public_token = :t", values={"t": token})
    if not r:
        raise HTTPException(status_code=404, detail="Not found.")
    return Response(content=bytes(r["image"]), media_type=r["image_type"],
                    headers={"Cache-Control": "public, max-age=86400"})


@router.get("/decor-refs/public/website")
async def public_website_items():
    """Photos marked 'show on website' — Build-a-Birthday adds them to its
    decor step. Empty list (not an error) before migration 041."""
    try:
        rows = await database.fetch_all(
            f"SELECT {_META_COLS} FROM decor_reference_images WHERE show_on_website "
            "AND theme IS NOT NULL AND tier IS NOT NULL AND cost IS NOT NULL ORDER BY created_at DESC")
    except Exception:
        logger.exception("decor-refs website list failed (run migration 041?)")
        return {"items": []}
    items = []
    for r in rows:
        o = _row_out(r)
        items.append({k: o[k] for k in ("id", "image_url", "theme", "tier", "cost", "age_group", "gender")})
    return {"items": items}


# ─── Website-uploaded designs in every backend decor search ─────────────
# 2026-11-09, per Shruti — "all decors on ui ... should by default come up
# on search bars in backend". The decors uploaded with "show on website"
# (ids "ref-<n>") live in the DB, not catalogue_data.THEMES, so they are
# added here to the sales-quote option list and the booking Decor dropdown.
_REF_OPTS: list = []


async def website_ref_options(refresh: bool = True) -> list:
    global _REF_OPTS
    if not refresh and _REF_OPTS:
        return _REF_OPTS
    try:
        rows = await database.fetch_all(
            f"SELECT {_META_COLS} FROM decor_reference_images WHERE show_on_website "
            "AND theme IS NOT NULL AND tier IS NOT NULL AND cost IS NOT NULL ORDER BY theme, tier")
    except Exception:
        logger.exception("decor-refs option list failed")
        return _REF_OPTS
    out = []
    for r in rows:
        img = public_image_url(r["public_token"])
        price = int(float(r["cost"]))
        out.append({"id": f"ref-{r['id']}", "name": f"{r['theme']} — {r['tier']} · Design {r['id']}", "theme": r["theme"], "tier": r["tier"],
                    "price": price, "tag": None, "image": img, "photos": [img],
                    "included": [], "needed": [], "excluded": [], "value": f"{r['theme']} - {r['tier']} · Design {r['id']}"})
    _REF_OPTS = out
    try:
        from routers import admin as _a
        import booking_pricing as _bp
        # 2026-11-16, per Shruti ("I added a new premium decor - science design
        # 13, but that's not showing up on the list"): a website design used to
        # go to the very end of the Decor dropdown, just above Custom Design —
        # far from its theme. Now it sits right after its theme's designs
        # (else just above the standard decors), with its photo, and its
        # photo / price / name stay current when edited.
        by_value = {o["value"]: o for o in _a.DECOR_OPTIONS}
        for o in out:
            entry = {"value": o["value"], "label": f"{o['value']} - Rs. {o['price']}", "image": o["image"]}
            if o["value"] in by_value:
                by_value[o["value"]].update(entry)
                continue
            opts = _a.DECOR_OPTIONS
            same = [i for i, x in enumerate(opts) if str(x.get("value", "")).lower().startswith(str(o["theme"]).lower() + " - ")]
            std = next((i for i, x in enumerate(opts) if x.get("value") in _a._STD_DECOR_NAMES.values()), len(opts) - 1)
            opts.insert(same[-1] + 1 if same else std, entry)
            by_value[o["value"]] = entry
            _a.DROPDOWN_VALUES.setdefault("svc_decor", set()).add(o["value"])
            _bp.DECOR_PRICES.setdefault(o["value"], o["price"])
    except Exception:
        logger.exception("decor-refs dropdown merge failed")
    return out


# ─── Decor options page (2026-10-08, per Shruti) ─────────────────────────
# decor-options.html?o=uni-signature,ledscreen-signature — the bigger photos
# + inclusions/exclusions for the decor options a sales quote lists
# (catalogue_data.decor_options). Public: the link is printed on the PDF.
@router.get("/decor-options/public")
async def public_decor_options(o: Optional[str] = None):
    import catalogue_data as cat
    ids = [x.strip() for x in (o or "").split(",") if x.strip()][:12]
    site = cat.SITE_BASE_URL.rstrip("/")
    items = []
    for tok in dict.fromkeys(ids):
        oid, _, q = tok.partition(":")   # "uni-signature:22000" = sales quote
        it = cat.decor_option(oid)
        if not it and oid.startswith("ref-"):
            it = next((x for x in await website_ref_options(refresh=False) if x["id"] == oid), None)
            if it:
                it = dict(it, photos=[])   # absolute URL kept in "image" below
        if not it:
            continue
        it = dict(it)
        try:
            it["quote"] = int(q) if q and int(q) > 0 else None
        except ValueError:
            it["quote"] = None
        if it["photos"] or not it.get("image"):
            it["photos"] = [f"{site}/{p}" for p in it["photos"]]
            it["image"] = it["photos"][0] if it["photos"] else None
        else:
            it["photos"] = [it["image"]]
        items.append(it)
    return {"items": items}


# ─── Return gifts on the digital party page (2026-11-30, per Shruti) ─────
@router.get("/gift-info/public")
async def public_gift_info(n: Optional[str] = None):
    """Photo + list price for gift names (decor-options.html Return gifts tab)."""
    import catalogue_data as cat
    site = cat.SITE_BASE_URL.rstrip("/")
    by = {g[1].lower(): g for g in cat.GIFTS}
    out = []
    for name in [x.strip() for x in (n or "").split("|") if x.strip()][:30]:
        g = by.get(name.lower())
        out.append({"name": name, "image": f"{site}/img/{g[2]}" if g and g[2] else None, "price": g[3] if g else None})
    return {"items": out}


@router.get("/activity-info/public")
async def public_activity_info(n: Optional[str] = None):
    """Photo + list price for activity names (decor-options.html Activities tab,
    2026-12-14 — every activity on the quote, not only the shows)."""
    import catalogue_data as cat
    site = cat.SITE_BASE_URL.rstrip("/")
    by = {a[1].lower(): a for a in cat.ACTIVITIES}
    out = []
    for name in [x.strip() for x in (n or "").split("|") if x.strip()][:30]:
        a = by.get(name.lower())
        img = cat.resolve_activity_image(a[0] if a else None, name)
        out.append({"name": name, "image": (img if str(img or "").startswith("http") else f"{site}/{img}") if img else None,
                    "price": (a[2] or None) if a else None, "flat": bool(a[3]) if a else None,
                    "note": cat.activity_venue_note(a[0] if a else None, name)})
    return {"items": out}


# ─── Custom-activity reference photos (2026-10-08, per Shruti) ───────────
# "for the custom activities, give an option to upload a reference photo
# which will come up in the pdf as well". Table: activity_ref_images
# (migration 045). The sales panel keeps the returned token on the custom
# activity (photo_token); the quotation PDF / party plan load it by token.
def activity_photo_url(token: str) -> str:
    return f"{PUBLIC_API_BASE}/api/activity-photos/public/{token}"


async def activity_photo_bytes(token: Optional[str]) -> Optional[bytes]:
    if not token:
        return None
    try:
        r = await database.fetch_one("SELECT image FROM activity_ref_images WHERE public_token = :t", values={"t": token})
    except Exception:
        logger.exception("activity photo read failed (run migration 045?)")
        return None
    return bytes(r["image"]) if r else None


@router.post("/admin/sales-leads/{lead_id}/activity-photo")
async def upload_activity_photo(lead_id: int, image: UploadFile = File(...),
                                uploaded_by: Optional[str] = Form(None),
                                x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    raw = await image.read(MAX_FILE_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="No image was received — please choose a file and try again.")
    if len(raw) > MAX_FILE_BYTES:
        raise HTTPException(status_code=400, detail="That image is too large — please keep it under 7 MB.")
    from image_convert import to_jpeg_if_heic
    raw, _m = to_jpeg_if_heic(raw)   # iPhone HEIC -> JPEG (2026-12-09)
    kind = _sniff(raw)
    if not kind:
        raise HTTPException(status_code=400, detail="Please upload a JPG, PNG or WEBP image.")
    tok = secrets.token_urlsafe(18)
    await database.execute(
        """INSERT INTO activity_ref_images (lead_id, public_token, image, image_type, image_name, uploaded_by)
           VALUES (:l, :t, :img, :k, :n, :by)""",
        values={"l": lead_id, "t": tok, "img": raw, "k": kind, "n": (image.filename or "")[:200] or None,
                "by": (uploaded_by or "").strip()[:80] or None})
    return {"token": tok, "url": activity_photo_url(tok)}


@router.get("/activity-photos/public/{token}")
async def public_activity_photo(token: str):
    r = await database.fetch_one("SELECT image, image_type FROM activity_ref_images WHERE public_token = :t", values={"t": token})
    if not r:
        raise HTTPException(status_code=404, detail="Not found.")
    return Response(content=bytes(r["image"]), media_type=r["image_type"],
                    headers={"Cache-Control": "public, max-age=86400"})
