"""
Vendor Master admin API (2026-09-10, per Shruti — "update the vendor
master... and link it to the admin panel"). Wraps vendor_master, first
populated from Shruti's supplier-tracking spreadsheet (see
backend/scripts/import_vendor_master.py and
migrations/022_relax_vendor_master_mobile.sql for the import itself).

Deliberately plain CRUD — vendor_master has none of the booking pages'
override/change-log machinery (booking_field_overrides, booking_change_log).
It's a straight team-maintained directory: what you save is what's there,
no "customer's choice vs assigned value" distinction, because there's no
customer-submitted original to preserve here.

duplicate_of_id already exists on the table (flagging a row as a dupe of
another vendor) but has no UI here yet — every row from the first import
had it blank; Shruti will be finding dupes by hand as she cleans this up,
so a proper "mark as duplicate of..." picker is a natural follow-up once
that becomes a real workflow rather than a hypothetical one.

2026-09-17, per Shruti — vendor onboarding: vendors now also arrive here
via the public form in routers/vendor_onboarding.py (bank/payment details
+ an optional cancelled-cheque upload — see migrations/031_vendor_
onboarding.sql), landing as an ordinary row here, just inactive and
flagged onboarding_source='self_submitted' / onboarding_reviewed=FALSE
until a team member opens and saves it. cancelled_cheque_file is BYTEA and
deliberately never selected in the list/get JSON responses below (it's
fetched raw, once, only by the dedicated download endpoint at the bottom)
— both to keep the list/detail responses light and because raw bytes
can't serialize into JSON anyway.
"""
import re
import json
import logging
from typing import Optional

import asyncio
from typing import List

from fastapi import APIRouter, File, Form, Header, HTTPException, Response, UploadFile
from pydantic import BaseModel

from database import database
from routers.admin import _require_admin, _to_ist_str
from routers.vendor_onboarding import clean_volunteer_profile, partner_missing, new_update_token

router = APIRouter()
logger = logging.getLogger(__name__)

VENDOR_FIELDS = [
    "name", "primary_contact_name", "primary_mobile", "alternate_mobile",
    "whatsapp_number", "email", "deals_in", "address", "locality", "city", "pincode",
    "timings", "website", "remarks", "is_active",
    "bank_account_holder_name", "bank_name", "bank_account_number", "bank_ifsc_code",
    "bank_account_type", "preferred_payment_mode", "gst_number",
    "bank_branch_name",   # 2026-11-27 (migration 092)
]

# Explicit column list for reads — everything EXCEPT the bytea file itself,
# which only the dedicated /cancelled-cheque endpoint below ever fetches.
VENDOR_READ_COLUMNS = VENDOR_FIELDS + [
    "vendor_id", "duplicate_of_id", "created_on", "updated_on",
    "onboarding_source", "onboarding_reviewed", "submitted_on",
    "cancelled_cheque_filename", "cancelled_cheque_content_type",
    # A vendor who already exists (matched by mobile number) and re-submits the
    # public form gets their new details parked here until a team member approves
    # them — see routers/vendor_onboarding.py and migrations/032.
    "pending_update", "pending_submitted_on",
    "pending_cheque_filename", "pending_cheque_content_type",
    # Event Volunteer answers (2026-10-10, migrations/046). The resume bytes are
    # only read by the /resume endpoint below.
    "volunteer_profile", "volunteer_tnc_accepted_at", "volunteer_tnc_version",
    "resume_filename", "resume_content_type",
    # Carnival Stalls & Mascots answers (2026-10-12, migrations/053).
    "carnival_profile",
    # Host answers (2026-10-14, migrations/059); photos are in vendor_catalogues.
    "host_profile",
    # DJ zones + rates (2026-10-21, migrations/074).
    "dj_profile",
]

# Fields a pending update is allowed to write when approved (never is_active,
# never the raw mobile number the vendor was matched on).
PENDING_APPLY_FIELDS = [
    "name", "primary_contact_name", "alternate_mobile", "whatsapp_number", "email",
    "deals_in", "address", "locality", "city", "pincode", "preferred_payment_mode", "gst_number",
    "bank_account_holder_name", "bank_name", "bank_account_number", "bank_ifsc_code", "bank_account_type",
    "bank_branch_name",
]

# A vendor needs a look if it was never reviewed OR has a held-back update.
_NEEDS_REVIEW_SQL = (
    "(onboarding_reviewed = FALSE OR pending_update IS NOT NULL OR pending_cheque_filename IS NOT NULL)"
)


class VendorRequest(BaseModel):
    name: str
    primary_contact_name: Optional[str] = None
    primary_mobile: Optional[str] = None
    alternate_mobile: Optional[str] = None
    whatsapp_number: Optional[str] = None
    email: Optional[str] = None
    deals_in: Optional[str] = None
    address: Optional[str] = None
    locality: Optional[str] = None
    city: Optional[str] = None
    pincode: Optional[str] = None
    timings: Optional[str] = None
    website: Optional[str] = None
    remarks: Optional[str] = None
    is_active: bool = True
    bank_account_holder_name: Optional[str] = None
    bank_name: Optional[str] = None
    bank_account_number: Optional[str] = None
    bank_ifsc_code: Optional[str] = None
    bank_account_type: Optional[str] = None
    bank_branch_name: Optional[str] = None
    preferred_payment_mode: Optional[str] = None
    gst_number: Optional[str] = None
    # Only sent by the Partners tab for Event Volunteers; None leaves it as is.
    volunteer_profile: Optional[dict] = None


def _row_out(r) -> dict:
    d = dict(r)
    # What the partner still has to fill in (volunteer questions, address,
    # alternate number, T&C, bank details) — 2026-10-10.
    d["missing"] = partner_missing(d)
    d["is_volunteer"] = "event volunteer" in (d.get("deals_in") or "").lower() or bool(d.get("volunteer_profile"))
    d["created_on_ist"] = _to_ist_str(d.pop("created_on", None))
    d["updated_on_ist"] = _to_ist_str(d.pop("updated_on", None))
    d["submitted_on_ist"] = _to_ist_str(d.pop("submitted_on", None))
    d["has_cancelled_cheque"] = bool(d.get("cancelled_cheque_filename"))
    pu = d.get("pending_update")
    if isinstance(pu, (str, bytes)):
        try:
            pu = json.loads(pu)
        except ValueError:
            pu = None
    d["pending_update"] = pu if isinstance(pu, dict) and pu else None
    d["has_pending_cheque"] = bool(d.pop("pending_cheque_filename", None))
    d.pop("pending_cheque_content_type", None)
    d["has_pending_update"] = bool(d["pending_update"]) or d["has_pending_cheque"]
    d["pending_submitted_on_ist"] = _to_ist_str(d.pop("pending_submitted_on", None))
    vp = d.get("volunteer_profile")
    if isinstance(vp, (str, bytes)):
        try:
            vp = json.loads(vp)
        except ValueError:
            vp = None
    d["volunteer_profile"] = vp if isinstance(vp, dict) else None
    d["volunteer_tnc_accepted_on_ist"] = _to_ist_str(d.pop("volunteer_tnc_accepted_at", None))
    d["has_resume"] = bool(d.pop("resume_filename", None))
    d.pop("resume_content_type", None)
    cp = d.get("carnival_profile")
    if isinstance(cp, (str, bytes)):
        try:
            cp = json.loads(cp)
        except ValueError:
            cp = None
    d["carnival_profile"] = cp if isinstance(cp, dict) else None
    hp = d.get("host_profile")
    if isinstance(hp, (str, bytes)):
        try:
            hp = json.loads(hp)
        except ValueError:
            hp = None
    d["host_profile"] = hp if isinstance(hp, dict) else None
    dp = d.get("dj_profile")
    if isinstance(dp, (str, bytes)):
        try:
            dp = json.loads(dp)
        except ValueError:
            dp = None
    d["dj_profile"] = dp if isinstance(dp, dict) else None
    return d


def _values_for_write(body: VendorRequest) -> dict:
    v = body.dict()
    v.pop("volunteer_profile", None)   # written separately, see _volunteer_set()
    v["name"] = v["name"].strip()
    if v.get("bank_ifsc_code"):
        v["bank_ifsc_code"] = v["bank_ifsc_code"].strip().upper() or None
    if v.get("gst_number"):
        v["gst_number"] = v["gst_number"].strip().upper() or None
    if v.get("preferred_payment_mode"):
        v["preferred_payment_mode"] = v["preferred_payment_mode"].strip().lower() or None
    return v


@router.get("/vendors")
async def list_vendors(q: Optional[str] = None, active_only: bool = False, pending_review: bool = False,
                        status: Optional[str] = None,
                        x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    where = []
    values: dict = {}
    if q:
        where.append(
            "(name ILIKE :q OR primary_contact_name ILIKE :q OR primary_mobile ILIKE :q "
            "OR alternate_mobile ILIKE :q OR whatsapp_number ILIKE :q OR email ILIKE :q "
            "OR deals_in ILIKE :q OR city ILIKE :q OR address ILIKE :q OR remarks ILIKE :q "
            # 2026-10-28: notes too, so a saved contact can be found by what was said about it.
            "OR EXISTS (SELECT 1 FROM vendor_notes vn WHERE vn.vendor_id = vendor_master.vendor_id AND vn.note ILIKE :q))"
        )
        values["q"] = f"%{q}%"
    if active_only:
        where.append("is_active = TRUE")
    # 2026-12-07, per Shruti: the Partners list shows active partners by
    # default, with a dropdown for inactive ones. Rows waiting for review
    # (new form / Slack submissions start inactive) stay in the default view
    # so the review queue never disappears.
    if status == "active":
        where.append(f"((is_active = TRUE AND duplicate_of_id IS NULL) OR {_NEEDS_REVIEW_SQL})")
    elif status == "inactive":
        where.append(f"((is_active = FALSE OR duplicate_of_id IS NOT NULL) AND NOT {_NEEDS_REVIEW_SQL})")
    if pending_review:
        where.append(_NEEDS_REVIEW_SQL)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    cols = ", ".join(VENDOR_READ_COLUMNS)
    rows = await database.fetch_all(
        f"SELECT {cols} FROM vendor_master {where_sql} ORDER BY (NOT {_NEEDS_REVIEW_SQL}) ASC, name ASC",
        values=values,
    )
    pending_row = await database.fetch_one(
        f"SELECT COUNT(*) AS cnt FROM vendor_master WHERE {_NEEDS_REVIEW_SQL}"
    )
    return {"vendors": [_row_out(r) for r in rows], "total": len(rows), "pending_review_count": pending_row["cnt"] or 0}


@router.get("/vendors/names")
async def list_vendor_names(x_admin_password: Optional[str] = Header(None)):
    """Active partner names only — for the "assigned partner" suggestions on
    a booking. Open to the sales login (security.SALES_ALLOWED), unlike
    /vendors, which carries contact and bank details. Declared before
    /vendors/{vendor_id} so "names" isn't read as an id."""
    _require_admin(x_admin_password)
    rows = await database.fetch_all(
        "SELECT name FROM vendor_master WHERE is_active = TRUE AND duplicate_of_id IS NULL "
        "AND COALESCE(TRIM(name), '') <> '' ORDER BY name ASC"
    )
    return {"names": [r["name"] for r in rows]}


@router.get("/vendors/contacts")
async def vendor_contacts(x_admin_password: Optional[str] = Header(None)):
    """Partner names + mobile, for picking a person on the training-code page
    (2027-01-01, per Shruti). Admin only."""
    if _require_admin(x_admin_password) != "admin":
        raise HTTPException(status_code=403, detail="Admins only.")
    rows = await database.fetch_all(
        "SELECT name, primary_contact_name, primary_mobile, alternate_mobile FROM vendor_master "
        "WHERE is_active = TRUE AND duplicate_of_id IS NULL AND COALESCE(TRIM(name), '') <> '' ORDER BY name ASC")
    out = []
    for r in rows:
        ph = r["primary_mobile"] or r["alternate_mobile"] or ""
        out.append({"name": r["name"], "contact": r["primary_contact_name"] or "", "phone": "" if ph == "1111111111" else ph})
    return {"partners": out}


@router.get("/vendors/bank-details")
async def vendor_bank_details(name: str = "", x_admin_password: Optional[str] = Header(None)):
    """Bank details of a partner by name, for the 'Account details' popup on a
    booking's Partners & expenses row (2026-12-07, per Shruti). Admin only."""
    if _require_admin(x_admin_password) != "admin":
        raise HTTPException(status_code=403, detail="Admins only.")
    n = (name or "").strip()
    if not n:
        raise HTTPException(status_code=400, detail="Type the partner's name first.")
    r = await database.fetch_one(
        """SELECT vendor_id, name, primary_contact_name, primary_mobile, bank_account_holder_name, bank_name,
                  bank_account_number, bank_ifsc_code, bank_branch_name, (cancelled_cheque_file IS NOT NULL) AS has_cheque
           FROM vendor_master WHERE LOWER(TRIM(name)) = LOWER(:n) OR LOWER(TRIM(primary_contact_name)) = LOWER(:n)
           ORDER BY is_active DESC, vendor_id LIMIT 1""", {"n": n})
    if not r:
        raise HTTPException(status_code=404, detail=f"{n} isn't in the partners list.")
    return dict(r)


@router.get("/vendors/{vendor_id}")
async def get_vendor(vendor_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    cols = ", ".join(VENDOR_READ_COLUMNS)
    row = await database.fetch_one(f"SELECT {cols} FROM vendor_master WHERE vendor_id = :id", {"id": vendor_id})
    if not row:
        raise HTTPException(status_code=404, detail="Vendor not found.")
    return _row_out(row)


# ─── Decor ratings (2026-12-06, per Shruti) ─────────────────────────────────
# Average of the stars given on decor-approvals.html for the job cards where
# this partner is the decorator (matched on name or contact name).
@router.get("/vendors/{vendor_id}/decor-ratings")
async def vendor_decor_ratings(vendor_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    v = await database.fetch_one("SELECT name, primary_contact_name FROM vendor_master WHERE vendor_id = :id", {"id": vendor_id})
    if not v:
        raise HTTPException(status_code=404, detail="Vendor not found.")
    names = [n.strip().lower() for n in (v["name"], v["primary_contact_name"]) if n and n.strip()]
    if not names:
        return {"count": 0, "average": None, "jobs": 0, "items": []}
    try:
        rows = await database.fetch_all(
            """SELECT c.lead_id, c.rating, c.rating_comment, c.rated_by, c.rated_at, l.event_date, l.child_names
                 FROM decor_job_cards c JOIN leads l ON l.lead_id = c.lead_id
                WHERE LOWER(TRIM(COALESCE(c.decorator, ''))) = ANY(CAST(:n AS TEXT[]))
                ORDER BY l.event_date DESC NULLS LAST""", {"n": names})
    except Exception:
        logger.exception(f"Vendor {vendor_id}: couldn't read decor ratings")
        return {"count": 0, "average": None, "jobs": 0, "items": []}
    rated = [r for r in rows if r["rating"]]
    avg = round(sum(r["rating"] for r in rated) / len(rated), 1) if rated else None
    items = [{"lead_id": r["lead_id"], "rating": r["rating"], "comment": r["rating_comment"] or "",
              "rated_by": r["rated_by"], "event_date": str(r["event_date"] or ""),
              "child": (str(r["child_names"] or "").split(",")[0] or "").strip()}
             for r in rows if r["rating"] or r["rating_comment"]][:20]
    return {"count": len(rated), "average": avg, "jobs": len(rows), "items": items}


# ─── Notes (2026-10-28, per Shruti) ─────────────────────────────────────────
# "give a comments box where I can input my thoughts so that later on I can
# fetch them." Added here (Partners tab) or in Slack #vendor-contacts
# (routers/slack_vendors.py); newest first.
class VendorNoteRequest(BaseModel):
    note: str
    added_by: Optional[str] = None


@router.get("/vendors/{vendor_id}/notes")
async def list_vendor_notes(vendor_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    rows = await database.fetch_all(
        "SELECT id, note, added_by, source, created_at FROM vendor_notes WHERE vendor_id = :v ORDER BY created_at DESC, id DESC",
        {"v": vendor_id})
    return {"notes": [{"id": r["id"], "note": r["note"], "added_by": r["added_by"], "source": r["source"],
                       "created_on_ist": _to_ist_str(r["created_at"])} for r in rows]}


@router.post("/vendors/{vendor_id}/notes")
async def add_vendor_note(vendor_id: int, body: VendorNoteRequest, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    note = (body.note or "").strip()
    if not note:
        raise HTTPException(status_code=400, detail="Please write a note.")
    if not await database.fetch_val("SELECT vendor_id FROM vendor_master WHERE vendor_id = :v", {"v": vendor_id}):
        raise HTTPException(status_code=404, detail="Vendor not found.")
    await database.execute(
        "INSERT INTO vendor_notes (vendor_id, note, added_by, source) VALUES (:v, :n, :b, 'admin')",
        {"v": vendor_id, "n": note[:5000], "b": (body.added_by or "")[:100]})
    return await list_vendor_notes(vendor_id, x_admin_password)


@router.delete("/vendors/{vendor_id}/notes/{note_id}")
async def delete_vendor_note(vendor_id: int, note_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    await database.execute("DELETE FROM vendor_notes WHERE id = :n AND vendor_id = :v", {"n": note_id, "v": vendor_id})
    return await list_vendor_notes(vendor_id, x_admin_password)


@router.get("/vendors/{vendor_id}/cancelled-cheque")
async def get_vendor_cancelled_cheque(vendor_id: int, pending: bool = False, x_admin_password: Optional[str] = Header(None)):
    """Streams back the raw file a vendor uploaded through the public
    onboarding form (or one added by hand later, if that's ever wired up).
    Admin-only, like everything else here — this is the one place the raw
    bytea column is actually read."""
    _require_admin(x_admin_password)
    # ?pending=true → the file a vendor sent through the form that is still
    # waiting for approval; otherwise the file currently on record.
    prefix = "pending_cheque" if pending else "cancelled_cheque"
    row = await database.fetch_one(
        f"SELECT {prefix}_file AS f, {prefix}_filename AS fn, {prefix}_content_type AS ct "
        "FROM vendor_master WHERE vendor_id = :id",
        {"id": vendor_id},
    )
    if not row or not row["f"]:
        raise HTTPException(status_code=404, detail="No file on file for this vendor.")
    # Never echo an unexpected type back: anything other than a known image/PDF is
    # served as a plain download, and the filename is stripped to safe characters.
    safe_types = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
    stored_type = row["ct"]
    content_type = stored_type if stored_type in safe_types else "application/octet-stream"
    disposition = "inline" if content_type in safe_types else "attachment"
    filename = re.sub(r"[^A-Za-z0-9._ -]", "_", row["fn"] or "cancelled-cheque").strip(" .")[:100] or "cancelled-cheque"
    return Response(
        content=bytes(row["f"]),
        media_type=content_type,
        headers={
            "Content-Disposition": f'{disposition}; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


# ─── Catalogues (Carnival Stalls & Mascots, 2026-10-12) ───────────────────
@router.get("/vendors/{vendor_id}/catalogues")
async def list_vendor_catalogues(vendor_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    try:
        rows = await database.fetch_all(
            "SELECT id, filename, content_type, size_bytes, created_at FROM vendor_catalogues "
            "WHERE vendor_id = :id ORDER BY id", {"id": vendor_id})
    except Exception:
        return {"files": []}   # table not created yet (migration 053)
    return {"files": [{"id": r["id"], "filename": r["filename"], "content_type": r["content_type"],
                       "size_bytes": r["size_bytes"], "uploaded_on": _to_ist_str(r["created_at"])} for r in rows]}


@router.get("/vendors/{vendor_id}/catalogues/{file_id}")
async def get_vendor_catalogue(vendor_id: int, file_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    row = await database.fetch_one(
        "SELECT filename, content_type, file_data FROM vendor_catalogues WHERE id = :f AND vendor_id = :v",
        {"f": file_id, "v": vendor_id})
    if not row:
        raise HTTPException(status_code=404, detail="File not found.")
    safe_types = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
    ct = row["content_type"] if row["content_type"] in safe_types else "application/octet-stream"
    fn = re.sub(r"[^A-Za-z0-9._ -]", "_", row["filename"] or "catalogue").strip(" .")[:100] or "catalogue"
    return Response(content=bytes(row["file_data"]), media_type=ct, headers={
        "Content-Disposition": f'{"inline" if ct in safe_types else "attachment"}; filename="{fn}"',
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@router.delete("/vendors/{vendor_id}/catalogues/{file_id}")
async def delete_vendor_catalogue(vendor_id: int, file_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    await database.execute("DELETE FROM vendor_catalogues WHERE id = :f AND vendor_id = :v", {"f": file_id, "v": vendor_id})
    return {"success": True}


# ─── Vendor item master (2026-11-12, per Shruti) ────────────────────────────
# What each partner offers: name, category, size, price, photo ... read from
# their catalogue (vendor_catalogue_reader.py, from Slack or the upload below)
# or added / edited by hand in the Partners tab. migrations/084.
ITEM_COLS = ["name", "category", "size_text", "price", "price_unit", "price_note", "description",
             "item_code", "age_group", "capacity", "is_active"]
IMPORT_JOBS: dict = {}   # vendor_id -> {"state": running|done|error, "msg": ...}


class VendorItemIn(BaseModel):
    name: Optional[str] = None
    category: Optional[str] = None
    size_text: Optional[str] = None
    price: Optional[float] = None
    price_unit: Optional[str] = None
    price_note: Optional[str] = None
    description: Optional[str] = None
    item_code: Optional[str] = None
    age_group: Optional[str] = None
    capacity: Optional[str] = None
    is_active: Optional[bool] = None


def _item_out(r) -> dict:
    d = {k: r[k] for k in ["id"] + ITEM_COLS + ["source_ref", "created_by"]}
    d["price"] = float(d["price"]) if d["price"] is not None else None
    d["has_photo"] = bool(r["has_photo"])
    d["updated_on_ist"] = _to_ist_str(r["updated_on"])
    return d


def _item_vals(body: VendorItemIn, partial: bool) -> dict:
    vals = body.model_dump(exclude_unset=partial)
    limits = {"name": 150, "category": 60, "size_text": 200, "price_unit": 40, "price_note": 300,
              "description": 2000, "item_code": 60, "age_group": 60, "capacity": 100}
    for k, n in limits.items():
        if k in vals:
            vals[k] = (re.sub(r"[ \t]+", " ", str(vals[k] or "")).strip()[:n]) or None
    if "price" in vals and vals["price"] is not None and not (0 <= vals["price"] < 1e9):
        raise HTTPException(status_code=400, detail="Please check the price.")
    if ("name" in vals or not partial) and not vals.get("name"):
        raise HTTPException(status_code=400, detail="Please give the item a name.")
    return vals


@router.get("/vendors/{vendor_id}/items")
async def list_vendor_items(vendor_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    try:
        rows = await database.fetch_all(
            f"SELECT id, {', '.join(ITEM_COLS)}, source_ref, created_by, updated_on, photo_data IS NOT NULL AS has_photo "
            "FROM vendor_items WHERE vendor_id = :v ORDER BY is_active DESC, category NULLS LAST, name", {"v": vendor_id})
    except Exception:
        rows = []   # table not created yet (migration 084)
    return {"items": [_item_out(r) for r in rows], "import": IMPORT_JOBS.get(vendor_id)}


@router.get("/vendors/{vendor_id}/items/{item_id}/photo")
async def get_vendor_item_photo(vendor_id: int, item_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    row = await database.fetch_one(
        "SELECT photo_data, photo_type FROM vendor_items WHERE id = :i AND vendor_id = :v", {"i": item_id, "v": vendor_id})
    if not row or not row["photo_data"]:
        raise HTTPException(status_code=404, detail="No photo.")
    ct = row["photo_type"] if row["photo_type"] in ("image/jpeg", "image/png", "image/webp") else "image/jpeg"
    return Response(content=bytes(row["photo_data"]), media_type=ct,
                    headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=600"})


@router.post("/vendors/{vendor_id}/items")
async def add_vendor_item(vendor_id: int, body: VendorItemIn, x_admin_password: Optional[str] = Header(None),
                          x_admin_name: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    vals = _item_vals(body, partial=False)
    vals.pop("is_active", None)
    if await database.fetch_val("SELECT 1 FROM vendor_items WHERE vendor_id = :v AND LOWER(name) = LOWER(:n)",
                                {"v": vendor_id, "n": vals["name"]}):
        raise HTTPException(status_code=400, detail="This partner already has an item with that name.")
    cols = list(vals)
    iid = await database.fetch_val(
        f"INSERT INTO vendor_items (vendor_id, {', '.join(cols)}, source_ref, created_by) "
        f"VALUES (:vendor_id, {', '.join(':' + c for c in cols)}, 'Added by hand', :by) RETURNING id",
        {"vendor_id": vendor_id, **vals, "by": (x_admin_name or "")[:100]})
    return {"success": True, "id": iid}


@router.put("/vendors/{vendor_id}/items/{item_id}")
async def update_vendor_item(vendor_id: int, item_id: int, body: VendorItemIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    vals = _item_vals(body, partial=True)
    if not vals:
        return {"success": True}
    try:
        await database.execute(
            f"UPDATE vendor_items SET {', '.join(f'{k} = :{k}' for k in vals)}, updated_on = NOW() "
            "WHERE id = :id AND vendor_id = :v", {**vals, "id": item_id, "v": vendor_id})
    except Exception as exc:
        if "vendor_items_vendor_name" in str(exc):
            raise HTTPException(status_code=400, detail="This partner already has an item with that name.")
        raise
    return {"success": True}


@router.post("/vendors/{vendor_id}/items/{item_id}/photo")
async def set_vendor_item_photo(vendor_id: int, item_id: int, photo: UploadFile = File(...),
                                x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    raw = await photo.read(10 * 1024 * 1024 + 1)
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="The photo is larger than 10 MB.")
    try:
        from PIL import Image
        import io
        from vendor_catalogue_reader import _jpeg
        data = _jpeg(Image.open(io.BytesIO(raw)))
    except Exception:
        raise HTTPException(status_code=400, detail="Please upload a JPG or PNG photo.")
    await database.execute("UPDATE vendor_items SET photo_data = :d, photo_type = 'image/jpeg', updated_on = NOW() "
                           "WHERE id = :i AND vendor_id = :v", {"d": data, "i": item_id, "v": vendor_id})
    return {"success": True}


@router.delete("/vendors/{vendor_id}/items/{item_id}")
async def delete_vendor_item(vendor_id: int, item_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    await database.execute("DELETE FROM vendor_items WHERE id = :i AND vendor_id = :v", {"i": item_id, "v": vendor_id})
    return {"success": True}


@router.post("/vendors/{vendor_id}/items/import")
async def import_vendor_catalogue(vendor_id: int, files: List[UploadFile] = File(...), note: str = Form(""),
                                  x_admin_password: Optional[str] = Header(None), x_admin_name: Optional[str] = Header(None)):
    """Read a catalogue (PDFs and/or page photos) into this partner's items.
    Runs in the background (a long PDF takes a minute or two); the page polls
    GET /vendors/{id}/items, whose "import" says how it went."""
    _require_admin(x_admin_password)
    if not await database.fetch_val("SELECT 1 FROM vendor_master WHERE vendor_id = :v", {"v": vendor_id}):
        raise HTTPException(status_code=404, detail="Vendor not found.")
    if (IMPORT_JOBS.get(vendor_id) or {}).get("state") == "running":
        raise HTTPException(status_code=400, detail="A catalogue for this partner is already being read.")
    got = []
    for f in files[:10]:
        raw = await f.read(40 * 1024 * 1024 + 1)
        if len(raw) > 40 * 1024 * 1024:
            raise HTTPException(status_code=400, detail=f"{f.filename} is larger than 40 MB.")
        mime = "application/pdf" if raw[:5] == b"%PDF-" else (
            "image/jpeg" if raw[:3] == b"\xff\xd8\xff" else "image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else
            "image/webp" if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" else "")
        if not mime:
            raise HTTPException(status_code=400, detail=f"{f.filename} is not a PDF or a photo.")
        got.append((raw, mime, f.filename or "catalogue"))
    if not got:
        raise HTTPException(status_code=400, detail="Please choose the catalogue file.")
    IMPORT_JOBS[vendor_id] = {"state": "running", "msg": f"Reading {len(got)} file(s)…"}

    async def run():
        from vendor_catalogue_reader import import_catalogue
        try:
            res = await import_catalogue(vendor_id, got, x_admin_name or "admin", note.strip()[:500])
            IMPORT_JOBS[vendor_id] = {"state": "done", "msg":
                f"Read {res['pages']} page(s): {res['added']} new item(s), {res['updated']} updated."}
        except Exception as exc:
            logger.exception("Catalogue import failed")
            IMPORT_JOBS[vendor_id] = {"state": "error", "msg": f"Couldn't read the catalogue: {str(exc)[:200]}"}
    asyncio.get_running_loop().create_task(run())
    return {"started": True}


@router.post("/vendors/{vendor_id}/update-link")
async def make_update_link(vendor_id: int, x_admin_password: Optional[str] = Header(None)):
    """A private link for this partner to complete their details (2026-10-10).
    Making a new link cancels the previous one. The page builds the full URL
    and the WhatsApp message from the token and the missing list."""
    _require_admin(x_admin_password)
    cols = ", ".join(VENDOR_READ_COLUMNS)
    row = await database.fetch_one(f"SELECT {cols} FROM vendor_master WHERE vendor_id = :id", {"id": vendor_id})
    if not row:
        raise HTTPException(status_code=404, detail="Vendor not found.")
    token, expires = await new_update_token(vendor_id)
    logger.info(f"Vendor {vendor_id}: update link made")
    return {"token": token, "expires_on_ist": _to_ist_str(expires), "missing": partner_missing(dict(row))}


@router.get("/vendors/{vendor_id}/resume")
async def get_vendor_resume(vendor_id: int, x_admin_password: Optional[str] = Header(None)):
    """An Event Volunteer's resume from the partner form (2026-10-10). PDFs and
    photos open in the browser; Word files download."""
    _require_admin(x_admin_password)
    row = await database.fetch_one(
        "SELECT resume_file AS f, resume_filename AS fn, resume_content_type AS ct FROM vendor_master WHERE vendor_id = :id",
        {"id": vendor_id},
    )
    if not row or not row["f"]:
        raise HTTPException(status_code=404, detail="No resume on file for this partner.")
    inline_types = {"image/jpeg", "image/png", "application/pdf"}
    word_types = {"application/msword", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
    ct = row["ct"] if row["ct"] in inline_types | word_types else "application/octet-stream"
    disposition = "inline" if ct in inline_types else "attachment"
    filename = re.sub(r"[^A-Za-z0-9._ -]", "_", row["fn"] or "resume").strip(" .")[:100] or "resume"
    return Response(content=bytes(row["f"]), media_type=ct, headers={
        "Content-Disposition": f'{disposition}; filename="{filename}"',
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
    })


@router.post("/vendors")
async def create_vendor(body: VendorRequest, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    if not body.name.strip():
        raise HTTPException(status_code=400, detail="Vendor name is required.")
    if not (body.primary_mobile or "").strip():
        raise HTTPException(status_code=400, detail="Primary mobile is required.")
    values = _values_for_write(body)
    # 2026-09-30, per Shruti: WhatsApp defaults to the mobile number when left blank.
    if not (values.get("whatsapp_number") or "").strip() and values.get("primary_mobile"):
        values["whatsapp_number"] = values["primary_mobile"]
    cols = ", ".join(VENDOR_FIELDS)
    placeholders = ", ".join(f":{k}" for k in VENDOR_FIELDS)
    read_cols = ", ".join(VENDOR_READ_COLUMNS)
    row = await database.fetch_one(
        f"INSERT INTO vendor_master ({cols}) VALUES ({placeholders}) RETURNING {read_cols}",
        values,
    )
    return _row_out(row)


@router.put("/vendors/{vendor_id}")
async def update_vendor(vendor_id: int, body: VendorRequest, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    if not body.name.strip():
        raise HTTPException(status_code=400, detail="Vendor name is required.")
    if not (body.primary_mobile or "").strip():
        raise HTTPException(status_code=400, detail="Primary mobile is required.")
    existing = await database.fetch_one("SELECT vendor_id, email FROM vendor_master WHERE vendor_id = :id", {"id": vendor_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Vendor not found.")
    values = _values_for_write(body)
    # Any admin save reviews the record — whether they activate it or
    # deliberately leave it inactive, it's no longer "pending review"
    # (2026-09-17, per the vendor-onboarding self-submission flow above).
    set_clause = ", ".join(f"{k} = :{k}" for k in VENDOR_FIELDS) + ", onboarding_reviewed = TRUE"
    if body.volunteer_profile is not None:
        set_clause += ", volunteer_profile = CAST(:volunteer_profile AS JSONB)"
        values["volunteer_profile"] = json.dumps(clean_volunteer_profile(body.volunteer_profile, strict=False), ensure_ascii=False)
    values["id"] = vendor_id
    read_cols = ", ".join(VENDOR_READ_COLUMNS)
    row = await database.fetch_one(
        f"UPDATE vendor_master SET {set_clause} WHERE vendor_id = :id RETURNING {read_cols}",
        values,
    )
    # Email added / changed (2026-11-29, per Shruti — "what if the email is
    # updated later?"): invite them to their upcoming parties now.
    new_email = (row["email"] or "").strip().lower() if row else ""
    if new_email and new_email != (existing["email"] or "").strip().lower():
        try:
            from routers.event_team import schedule_partner_invites
            schedule_partner_invites(row["name"], row["primary_contact_name"])
        except Exception:
            logger.exception(f"Vendor {vendor_id}: couldn't queue calendar invites")
    return _row_out(row)


@router.post("/vendors/{vendor_id}/pending/apply")
async def apply_pending_update(vendor_id: int, x_admin_password: Optional[str] = Header(None)):
    """Approve what an existing vendor sent through the public onboarding form:
    writes the held-back values (and cheque file, if any) onto the vendor and
    marks it reviewed. Only the whitelisted fields above can ever be written."""
    _require_admin(x_admin_password)
    row = await database.fetch_one(
        "SELECT pending_update, pending_cheque_filename FROM vendor_master WHERE vendor_id = :id",
        {"id": vendor_id},
    )
    if not row:
        raise HTTPException(status_code=404, detail="Vendor not found.")
    pu = row["pending_update"]
    if isinstance(pu, (str, bytes)):
        try:
            pu = json.loads(pu)
        except ValueError:
            pu = None
    pu = pu if isinstance(pu, dict) else {}
    has_file = bool(row["pending_cheque_filename"])
    if not pu and not has_file:
        raise HTTPException(status_code=404, detail="There is nothing waiting for approval on this vendor.")
    sets, values = [], {"id": vendor_id}
    for k in PENDING_APPLY_FIELDS:
        if k in pu and pu[k] not in (None, ""):
            sets.append(f"{k} = :{k}")
            values[k] = pu[k]
    if has_file:
        sets += [
            "cancelled_cheque_file = pending_cheque_file",
            "cancelled_cheque_filename = pending_cheque_filename",
            "cancelled_cheque_content_type = pending_cheque_content_type",
        ]
    sets += [
        "pending_update = NULL", "pending_submitted_on = NULL",
        "pending_cheque_file = NULL", "pending_cheque_filename = NULL", "pending_cheque_content_type = NULL",
        "onboarding_reviewed = TRUE",
    ]
    read_cols = ", ".join(VENDOR_READ_COLUMNS)
    out = await database.fetch_one(
        f"UPDATE vendor_master SET {', '.join(sets)} WHERE vendor_id = :id RETURNING {read_cols}", values
    )
    logger.info(f"Vendor {vendor_id}: pending onboarding update applied")
    return _row_out(out)


@router.post("/vendors/{vendor_id}/pending/dismiss")
async def dismiss_pending_update(vendor_id: int, x_admin_password: Optional[str] = Header(None)):
    """Keep the vendor's current details and throw away what was held back."""
    _require_admin(x_admin_password)
    read_cols = ", ".join(VENDOR_READ_COLUMNS)
    out = await database.fetch_one(
        "UPDATE vendor_master SET pending_update = NULL, pending_submitted_on = NULL, "
        "pending_cheque_file = NULL, pending_cheque_filename = NULL, pending_cheque_content_type = NULL, "
        f"onboarding_reviewed = TRUE WHERE vendor_id = :id RETURNING {read_cols}",
        {"id": vendor_id},
    )
    if not out:
        raise HTTPException(status_code=404, detail="Vendor not found.")
    logger.info(f"Vendor {vendor_id}: pending onboarding update dismissed")
    return _row_out(out)


# ─── Decorator rate cards (2026-10-08, per Shruti) ──────────────────────────
# Rate cards decorators submit with the public partner form (see
# routers/vendor_onboarding.py and migrations/044). Read by
# decor-rate-cards.html, which lines decorators up side by side so the team
# can pick the best fit on price and quality. Admin-only (security.py keeps
# every /api/admin call closed to the sales login unless listed there).
@router.get("/decor-rate-cards")
async def list_decor_rate_cards(x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    rows = await database.fetch_all(
        """SELECT c.id, c.vendor_id, c.vendor_name, c.mobile, c.language, c.rate_card,
                  c.reviewed, c.submitted_on,
                  v.is_active, v.locality, v.city, v.pincode, v.name AS vendor_master_name,
                  COALESCE((SELECT array_agg(p.id ORDER BY p.id) FROM decor_rate_card_photos p
                            WHERE p.rate_card_id = c.id), '{}') AS photo_ids
             FROM decor_rate_cards c
             LEFT JOIN vendor_master v ON v.vendor_id = c.vendor_id
            ORDER BY c.submitted_on DESC, c.id DESC"""
    )
    out = []
    for r in rows:
        d = dict(r)
        card = d.get("rate_card")
        if isinstance(card, (str, bytes)):
            try:
                card = json.loads(card)
            except ValueError:
                card = {}
        d["rate_card"] = card if isinstance(card, dict) else {}
        d["photo_ids"] = list(d.get("photo_ids") or [])
        d["submitted_on_ist"] = _to_ist_str(d.pop("submitted_on", None))
        out.append(d)
    return out


@router.get("/decor-rate-cards/photos/{photo_id}")
async def get_decor_rate_card_photo(photo_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    row = await database.fetch_one(
        "SELECT image, image_type FROM decor_rate_card_photos WHERE id = :id", {"id": photo_id}
    )
    if not row:
        raise HTTPException(status_code=404, detail="Photo not found.")
    kind = row["image_type"] if row["image_type"] in ("image/jpeg", "image/png", "image/webp") else "application/octet-stream"
    return Response(content=bytes(row["image"]), media_type=kind,
                    headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600"})


@router.post("/decor-rate-cards/{card_id}/reviewed")
async def mark_decor_rate_card_reviewed(card_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    done = await database.fetch_val(
        "UPDATE decor_rate_cards SET reviewed = TRUE WHERE id = :id RETURNING id", {"id": card_id}
    )
    if not done:
        raise HTTPException(status_code=404, detail="Rate card not found.")
    return {"ok": True}
