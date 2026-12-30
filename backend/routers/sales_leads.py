"""
Sales lead / event playbook module (2026-09-16).

The real flow, per Shruti:
  1. A sales team member logs into this module with the shared admin
     password (same as packaging.html / admin.html — _require_admin,
     reused from routers.admin) and registers a lead. That's a REAL row in
     `leads`, tagged lead_origin='sales_module' so it's distinguishable
     from the public website's submissions (lead_origin defaults to
     'website' for everything else). It shows up in admin.html's normal
     Leads tab like any other lead — nothing about the existing pipeline,
     search, or booking dashboard needs to change.
  2. Sales fills in client & event details (mapped onto existing `leads`
     columns wherever one already fits, see LEAD_FIELD_MAP below), event
     requirements + cost, the event schedule, and notes — everything
     sales-module-specific lives in lead_sales_playbook, one row per lead,
     linked by lead_id (same FK pattern packaging_lists.lead_id uses).
  3. Once the booking is confirmed, sales records the Grand Total and
     balance received (leads.client_budget / order_advance /
     payment_method — the exact columns admin.html's Billing & Rewards
     panel already reads) and sends the lead to ops. This reuses
     routers.admin._do_convert_lead — the exact same is_booking flip
     admin.html's "Converted" status performs — so the row moves into the
     Bookings tab exactly as it would from the website pipeline, and
     playbook_stage moves to 'sent_to_ops'.
  4. Ops (Shruti) fills in the rest of the playbook — a volunteer (and
     materials, where relevant) per chosen activity, who's doing decor /
     music, the lead volunteer, the general volunteer list, the ops lead
     — then marks playbook_stage -> 'ops_ready'.
  5. The finished playbook prints as an A4, 2-page sheet from
     sales-lead-print.html via the browser's own Print -> Save as PDF (no
     server-side PDF rendering) — same visual design as the
     Wondershop_Order_Lead_Form.docx template already in use, just
     populated from real data instead of blank.

See migrations/028_sales_lead_sheets.sql for the schema. Every endpoint
here is admin-password gated (there is no public/no-login surface in this
module, unlike packaging's staff share-links) — this is an internal sales
+ ops tool, per Shruti's description of how it's actually used.
"""
import json
import re
import logging
from datetime import datetime, timedelta, date, timezone
from typing import Optional, Dict, Any, List

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel

from database import database
from config import settings
from routers.admin import (
    _require_admin, _do_convert_lead, _sync_discount_to_agreed_total, _gift_order_payload,
    LEAD_STATUS_OPTIONS, NON_CONVERT_REASON_OPTIONS, NON_CONVERT_STATUSES,
)
from catalogue_data import (
    DECOR_TIER_META, THEMES, HOST_TIER_PRICES, DJ_TIER_PRICES,
    PHOTO_TIER_PRICES, PHOTO_TIER_FEATURES, PINATA_TIER_PRICES,
    PACKAGING_LABELS, ACTIVITIES, GIFTS, ACTIVE_GIFTS, EINVITE_TIER_PRICES, SAVE_THE_DATE_PRICE,
    THEME_PREFERENCE_NAMES,
    SPY_HOST_INCLUDED_IDS, SPY_HOST_INCLUDED_NAMES, SPY_INCLUDED_HOST_TIER,
    host_tier_for_quote, spy_host_included_by, banded_activity_price, engagement_from_price, LEAD_SOURCES, activity_venue_note, greeting_name,
)

router = APIRouter()
logger = logging.getLogger(__name__)

IST_OFFSET = timedelta(hours=5, minutes=30)


def _to_ist_str(dt) -> Optional[str]:
    if not dt:
        return None
    ist = dt + IST_OFFSET
    return ist.strftime("%d %b %Y, %I:%M %p") + " IST"


def _to_ts_ms(dt) -> Optional[float]:
    """Epoch milliseconds — used by the list view's client-side column
    sorting (created/last-modified), since the IST display string above
    isn't lexically sortable."""
    return dt.timestamp() * 1000 if dt else None


# ─── catalogue (real site pricing) ─────────────────────────────────────────
# Cross-checked directly against builder.html's own tier cards / filter
# chips (2026-09-16) rather than reusing earlier assumptions — see the
# comments below on each spot that turned out to disagree with the live
# site and was corrected.

MUSIC_LABELS = {"Classic": "Music Essential", "Premium": "Music Plus"}
MUSIC_ADDONS = [{"name": "Music Lights", "price": 1500}, {"name": "Smoke Machine", "price": 2000}]
# Decor add-ons (2026-10-24, per Shruti) — Rs 1,500 each; "tiers" = the decor
# tiers that don't already include them (mirrors builder.html DECOR_ADDONS and
# booking_pricing.DECOR_ADDONS). Saved on requirements.decor.addons.
from catalogue_data import rental_desc   # tables & chairs on rent (2026-10-25)


DECOR_ADDONS = [{"name": "Cake Table", "price": 1500, "tiers": ["Classic", "Premium"]},
                {"name": "Age Light", "price": 1500, "tiers": ["Classic", "Premium"]},
                # standard add-on on every tier (2026-12-12, per Shruti)
                {"name": "Cutouts", "price": 1500, "tiers": ["Classic", "Premium", "Luxury", "Signature"]},
                # 2026-11-01, per Shruti — offered with Science Luxury decor (Luxury tier).
                {"name": "Welcome Arch + Welcome Board", "price": 3000, "tiers": ["Luxury"]},
                # 2026-11-13, per Shruti — for the tiers that don't include them.
                {"name": "Welcome Board", "price": 1000, "tiers": ["Classic", "Premium"]},
                {"name": "Welcome Arch", "price": 1750, "tiers": ["Classic", "Premium", "Luxury"]},
                # Harry Potter only (2026-12-12, per Shruti)
                {"name": "Platform 9¾ Entrance", "price": 2500, "tiers": ["Classic", "Premium", "Luxury", "Signature"], "theme": "harry"},
                {"name": "Harry Potter Table Setup", "price": 5000, "tiers": ["Classic", "Premium", "Luxury", "Signature"], "theme": "harry",
                 "note": "up to 16 kids, + ₹999 per 4 more"}]
# Photographer tier cards in builder.html display "Classic Package" /
# "Premium Package" / "Signature Package" — not the bare tier word.
PHOTO_LABELS = {"Classic": "Classic Package", "Premium": "Premium Package", "Signature": "Signature Package"}
# Return Gifts step's own "Filter by Type" chips (builder.html #s8) — the
# real categories, not a guessed utility/stationery split.
RETURN_GIFT_TYPES = ["Bags & Pouches", "Games", "Personalized", "Stationery", "Home & Lifestyle"]
# Decor tier order as Shruti asked for it on the sales form.
DECOR_TIER_ORDER = ["Classic", "Premium", "Signature", "Luxury"]
# Venue Type — same options + labels as builder.html's own Venue Type
# picker (#s0 venueGrid / checkout coVenueGrid), verified directly against
# the live markup (2026-09-16, per Shruti: "add venue type in event
# details (take options from website)").
VENUE_TYPES = [
    {"value": "Home", "label": "Home"},
    {"value": "Home Terrace", "label": "Home Terrace"},   # 2026-12-02, per Shruti
    {"value": "Home Garden", "label": "Home Garden"},     # 2026-12-02, per Shruti
    {"value": "Society Banquet", "label": "Banquet Hall"},
    # 2026-10-07, per Shruti — "add society banquet hall and turf. remove outdoor"
    {"value": "Society Banquet Hall", "label": "Society Banquet Hall"},
    {"value": "Club", "label": "Club / Resort"},
    {"value": "Restaurant", "label": "Restaurant"},
    {"value": "Turf", "label": "Turf"},
    {"value": "Play Area", "label": "Play Area"},   # 2026-10-12, per Shruti
    {"value": "Other", "label": "Other"},
    {"value": "Not Decided", "label": "Not Decided Yet"},
]

# Return Gift Tags ("Personalised Thank You Note") pricing — mirrors
# builder.html's own TAG_NOTE_UNIT_PRICE / TAG_NOTE_MIN_QTY exactly
# (₹10/item, billed for at least 15 items even if fewer return gifts are
# ordered). This REPLACES an earlier GIFT_TAG_FEE=15 / free-above-₹35,000
# pair that was never actually checked against the live site despite a
# comment here claiming it had been — corrected 2026-09-16 per Shruti:
# "price for return gift tags... is not getting added — pick up the
# pricing from the website".
TAG_NOTE_UNIT_PRICE = 10
TAG_NOTE_MIN_QTY = 15

# Packaging (Paper Gift Bag / Gift Wrap / Both) — mirrors builder.html's
# own PACKAGING_UNIT_PRICE exactly. Quantity basis is the same return-gift
# quantity the tag-note price above uses (packagingQty() on the live
# site). Added 2026-09-16 alongside the return-gift-tags fix, per the same
# request ("...paper gift bag, gift wrap is not getting added").
PACKAGING_UNIT_PRICE = {"paper-bag": 35, "wrap": 30, "both": 60}

# Pinata add-ons — sales-only (no equivalent on the live customer site).
# Bags: flat ₹12/bag, one bag per child by default (kids_count), same
# per-child pattern activities already use — no manual quantity entry.
# (2026-09-16, per Shruti — two corrections in sequence: first "₹10/bag",
# then "₹150 for 15 bags, packs of 15", then finally "remove quantity
# from pinata bags, just charge 12 rs. per bag" — this is the final,
# current figure and it replaces the pack-of-15 model entirely.)
# Fillings have no fixed price yet — "team will confirm once we build the
# pinata - mention it on UI" — so that catalogue entry is note-only, with
# no unit price / cost field.
PINATA_BAG_UNIT_PRICE = 12


@router.get("/admin/sales-leads/catalogue")
async def get_catalogue(x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    c = _build_catalogue()
    # Website-uploaded decor designs too (2026-11-09, per Shruti).
    from routers.decor_refs import website_ref_options
    refs = await website_ref_options()
    have = {o["id"] for o in c.get("decor_options") or []}
    c["decor_options"] = (c.get("decor_options") or []) + [
        {k: o.get(k) for k in ("id", "name", "price", "tier", "theme", "tag", "image")} for o in refs if o["id"] not in have]
    names = {t["name"].lower() for t in c.get("decor_themes") or []}
    for o in refs:
        if o["theme"].lower() not in names:
            names.add(o["theme"].lower())
            c.setdefault("decor_themes", []).append({"id": o["id"], "name": o["theme"]})
    return c


def _build_catalogue() -> dict:
    """The sales panel's price lists (also used server-side by _mrp_total,
    so the server's default Sales Quote matches the page's Grand Total)."""
    # Decor: tier is a plain pick list now (+ "Others") — cost is typed in
    # by the sales person, not auto-filled, since a real quote is often
    # negotiated off-tier. Reference prices are still sent along so the
    # frontend can show them as a hint. decor_themes is the named-design
    # picker ("select from an existing decor") sourced from the same THEMES
    # list the public builder uses.
    decor_tiers = [{"name": t, "price": DECOR_TIER_META[t]["price"]} for t in DECOR_TIER_ORDER if t in DECOR_TIER_META]
    decor_themes = [{"id": t["id"], "name": t["n"]} for t in THEMES]
    # Decor options to show the client side by side (2026-10-08).
    from catalogue_data import decor_options as _decor_options
    decor_option_list = [{"id": x["id"], "name": x["name"], "price": x["price"], "tier": x["tier"], "theme": x["theme"], "tag": x.get("tag"), "image": x.get("image")} for x in _decor_options()]
    # Host: no tier dropdown anymore (Shruti — "remove dropdown, just keep
    # cost") — reference prices are still sent for the hint text next to
    # the free-entry cost field.
    host_reference = [{"name": tier, "price": price} for tier, price in HOST_TIER_PRICES.items()]
    # 2026-09-17, per Shruti — sales module e-invite section: "give an
    # option for video invite and save the date. charges same as the
    # website." Static/Video + Reminder pricing straight from
    # EINVITE_TIER_PRICES (see catalogue_data.py for where that's sourced
    # from). Save the Date isn't a real website item — Shruti confirmed it
    # has no fixed price and is quoted per-lead, so it's not in this list;
    # the frontend renders it as a plain cost-entry add-on instead.
    einvite_type = [{"name": name, "price": price} for name, price in EINVITE_TIER_PRICES.items()]
    from catalogue_data import music_inclusions as _mi
    music = [{"name": MUSIC_LABELS.get(tier, tier), "price": price, "incl": _mi(tier)} for tier, price in DJ_TIER_PRICES.items()]
    photographer = [
        {"name": PHOTO_LABELS.get(tier, tier), "price": price, "features": PHOTO_TIER_FEATURES.get(tier, [])}
        for tier, price in PHOTO_TIER_PRICES.items()
    ]
    # Pinata: builder.html's own card names ARE "Square Pinata" / "Circle
    # Pinata" / etc. verbatim — a previous draft of this endpoint shortened
    # them to "Square"/"Circle", which drifted from the live site. Fixed to
    # match exactly.
    pinata_type = [
        {"name": name, "price": price} for name, price in PINATA_TIER_PRICES.items()
    ] + [{"name": "Custom", "price": None, "note": "No fixed price — quote separately"}]
    # Packaging: real site labels + real site unit prices, plus a "None"
    # option — Shruti's sales form needs to record when a client doesn't
    # want packaging at all, which isn't a real builder.html choice but is
    # a real sales scenario (None carries no price).
    packaging = [
        {"id": pid, "label": label, "price": PACKAGING_UNIT_PRICE.get(pid)}
        for pid, label in PACKAGING_LABELS.items()
    ] + [{"id": "none", "label": "None", "price": None}]
    activities = [
        {"id": aid, "name": name, "price": price, "flat": flat, "note": activity_venue_note(aid)}
        for aid, name, price, flat in ACTIVITIES
    ]
    return_gifts_catalogue = [{"id": gid, "name": name, "price": price} for gid, name, _img, price in ACTIVE_GIFTS]

    return {
        "decor_tiers": decor_tiers,
        "decor_themes": decor_themes,
        "decor_options": decor_option_list,
        # Party theme picker (Client & Event Details) — every theme a customer
        # can choose on the website, incl. Among Us / Imposter, which have no
        # decor designs and so are not in decor_themes (2026-10-03).
        "theme_options": THEME_PREFERENCE_NAMES,
        "host_reference": host_reference,
        # Spy activity -> Signature host included at no extra cost (2026-10-05);
        # the page's twin of catalogue_data.spy_host_included_by().
        "spy_host": {"ids": sorted(SPY_HOST_INCLUDED_IDS), "names": sorted(SPY_HOST_INCLUDED_NAMES),
                     "tier": SPY_INCLUDED_HOST_TIER},
        "music": music,
        "music_addons": MUSIC_ADDONS,
        "decor_addons": DECOR_ADDONS,
        "photographer": photographer,
        "einvite_type": einvite_type,
        "save_the_date_price": SAVE_THE_DATE_PRICE,
        "pinata_type": pinata_type,
        "packaging": packaging,
        "activities": activities,
        "return_gift_types": RETURN_GIFT_TYPES,
        "return_gifts_catalogue": return_gifts_catalogue,
        "return_gift_tags": {
            "unit_price": TAG_NOTE_UNIT_PRICE,
            "min_qty": TAG_NOTE_MIN_QTY,
            "note": f"₹{TAG_NOTE_UNIT_PRICE:.0f}/item, billed for at least {TAG_NOTE_MIN_QTY} items",
        },
        "pinata_bags": {
            "unit_price": PINATA_BAG_UNIT_PRICE,
            "note": f"₹{PINATA_BAG_UNIT_PRICE:.0f}/bag, one per child",
        },
        "pinata_fillings": {
            "note": "Price to be confirmed by the team once the pinata is built",
        },
        "cake_note": "Starting ₹1,850/kg (brochure)",
        # Same lead-status pipeline admin.html's Leads tab uses — lets the
        # sales list/detail views render an identical status dropdown +
        # non-conversion-reason picker (2026-09-16, per Shruti: "add a
        # button to update status ... same as admin module").
        "lead_status_options": LEAD_STATUS_OPTIONS,
        "non_convert_reason_options": NON_CONVERT_REASON_OPTIONS,
        "non_convert_statuses": sorted(NON_CONVERT_STATUSES),
        "venue_types": VENUE_TYPES,
    }


# ─── field mapping ──────────────────────────────────────────────────────────

# Client & event detail keys the frontend uses -> the real `leads` column.
# Reuses existing columns wherever one already fits (this is what makes a
# sales-module lead a first-class row in the same Leads/Bookings pipeline
# admin.html already runs) instead of shadowing them in a side table.
LEAD_FIELD_MAP = {
    "client_name": "parent_name",
    "mobile": "phone",
    # 2026-10-02, per Shruti — "add email id as well in the sales module".
    # leads.email is the same column the website checkout and the booking
    # emails (confirmation/invoice) already use.
    "email": "email",
    "child_name": "child_names",
    "child_age": "child_ages",
    "child_gender": "child_genders",
    "child_birth_date": "child_dobs",   # 2026-12-30 — same as the booking's Child DOB(s) (migration 103 backfill)
    "event_date": "event_date",
    "event_start_time": "event_time",
    "venue": "venue",
    # 2026-10-15, per Shruti — same column the admin booking's "Venue Maps
    # Link" uses (migration 006), so it carries over when the lead converts.
    "venue_maps_link": "venue_maps_link",
    "theme": "theme",
    "kids_count": "kids_count",
    # 010_order_form.sql already added this column for exactly this purpose
    # ("Event Sales Lead") — reused rather than duplicated.
    "sales_lead_name": "event_sales_lead",
    # 2026-09-22, per Shruti bug report — "Total Agreed with Client" (and
    # its neighbouring balance/payment fields) looked editable like every
    # other field on the page but was never wired to save at all; see the
    # client_budget_manual column (migration 035) and the mirror-skip logic
    # in _full_detail() below for why a plain autosave alone wasn't enough.
    "client_budget": "client_budget",
    "order_advance": "order_advance",
    "payment_method": "payment_method",
    # 2026-10-12 — Instagram ad leads (routers/aisensy_webhook.py): "Ad shown"
    # is filled from AiSensy when it sends the ad's details; editable so the
    # team can fill it in from AiSensy's Ad Manager when it doesn't.
    "ad_shown": "ad_shown",
    # 2026-10-17, per Shruti — "let the user edit lead source as well".
    "lead_source": "lead_source",
}

# LEAD_FIELD_MAP keys whose target `leads` column is a real numeric type
# (kids_count is INTEGER) — coerced in patch_sheet() below since `fields`
# is untyped (Dict[str, Any]) and a raw JS input's .value arrives as a
# string, which Postgres's raw-SQL binding otherwise rejects outright.
NUMERIC_LEAD_FIELDS = {"kids_count"}

# Same defense-in-depth as NUMERIC_LEAD_FIELDS above, but for the two
# DECIMAL(10,2) money columns now editable via the generic PATCH (see
# LEAD_FIELD_MAP) — coerced with float(), not int(), since these carry
# paise.
NUMERIC_FLOAT_LEAD_FIELDS = {"client_budget", "order_advance"}


def _to_date(val):
    """leads.event_date is a DATE column and asyncpg will only bind a real
    date object to it — the "2026-10-20" string the page sends was rejected
    with a 500 (found 2026-10-01 while replaying a sales booking end to
    end). Blank -> None; anything that isn't YYYY-MM-DD -> a clear 400."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return None
    if isinstance(val, date):
        return val
    try:
        return date.fromisoformat(str(val).strip()[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="Event date must be a date (YYYY-MM-DD).")

# Scalar fields that live on lead_sales_playbook (not on `leads`).
PLAYBOOK_SCALAR_FIELDS = [
    "event_end_time", "venue_handover_time", "packup_time", "packup_strict", "venue_type",
    "notes_special_instructions", "notes_changes_updates",
    "volunteers_general", "lead_volunteer", "decor_assigned_to",
    "music_assigned_to", "ops_lead_name",
    "post_event_missing_items", "post_event_client_feedback", "post_event_internal_notes",
    # 2026-09-16, per Shruti: "add a t&c column, to be input by the
    # salesman - optional" — free text, saved via the same generic
    # saveField()/PATCH path as the notes fields above, section 6 (Confirm
    # Booking & Balance) on the frontend.
    "terms_conditions",
]


# ─── request/response models ───────────────────────────────────────────────

class SheetIn(BaseModel):
    created_by: str
    client_name: Optional[str] = None
    mobile: Optional[str] = None
    child_name: Optional[str] = None
    child_age: Optional[str] = None
    child_gender: Optional[str] = None
    event_date: Optional[str] = None
    event_start_time: Optional[str] = None
    event_end_time: Optional[str] = None
    venue: Optional[str] = None
    venue_handover_time: Optional[str] = None
    packup_time: Optional[str] = None
    kids_count: Optional[int] = None
    sales_lead_name: Optional[str] = None
    requirements: Optional[Dict[str, Any]] = None
    notes_special_instructions: Optional[str] = None
    notes_changes_updates: Optional[str] = None


class PatchIn(BaseModel):
    updated_by: str
    fields: Dict[str, Any] = {}                     # any subset of LEAD_FIELD_MAP / PLAYBOOK_SCALAR_FIELDS keys
    requirements: Optional[Dict[str, Any]] = None    # shallow-merged in, category by category
    event_schedule: Optional[list] = None            # full replace — [{"time","item"}]
    call_log: Optional[list] = None                  # full replace — see _clean_call_log (2026-10-07)
    # 2026-09-25, per Shruti — "the save button in sales page is a live
    # save. I don't want that. I want the user to update all the values
    # and then click on save like a standard form." sales-leads.html no
    # longer calls /activities, /activities/remove or /activities/field
    # as each one is clicked — it stages every edit (including the
    # Activities list) client-side and sends it all through this one PATCH
    # when the sales rep clicks Save. Full replace, same pattern as
    # event_schedule above — the frontend always sends the complete
    # desired activities array, never a delta.
    activities: Optional[list] = None


class ActivityIn(BaseModel):
    updated_by: str
    id: Optional[str] = None
    name: str
    price: Optional[float] = None
    flat: Optional[bool] = None


class ActivityFieldIn(BaseModel):
    # ops filling in volunteer/materials against an already-chosen activity
    updated_by: str
    id: str
    volunteer: Optional[str] = None
    materials: Optional[str] = None


class ActivityRemoveIn(BaseModel):
    updated_by: str
    id: Optional[str] = None
    name: Optional[str] = None


class NewActivityIn(BaseModel):
    added_by: str
    text: str


class ConfirmBookingIn(BaseModel):
    updated_by: str
    grand_total: Optional[float] = None
    advance_received: Optional[float] = None
    payment_method: Optional[str] = None


class OpsReadyIn(BaseModel):
    updated_by: str


# ─── helpers ────────────────────────────────────────────────────────────────

async def _log(playbook_id: int, actor: str, action: str, detail: Optional[str] = None):
    await database.execute(
        "INSERT INTO lead_sales_playbook_log (playbook_id, actor, action, detail) VALUES (:pid, :actor, :action, :detail)",
        values={"pid": playbook_id, "actor": actor, "action": action, "detail": detail},
    )


async def _get_lead_row(lead_id: int):
    row = await database.fetch_one(
        "SELECT * FROM leads WHERE lead_id = :id AND lead_origin = 'sales_module'", values={"id": lead_id}
    )
    if not row:
        raise HTTPException(status_code=404, detail="This sales lead worksheet doesn't exist (or isn't a sales-module lead).")
    return row


async def _get_playbook_row(lead_id: int):
    row = await database.fetch_one("SELECT * FROM lead_sales_playbook WHERE lead_id = :id", values={"id": lead_id})
    if not row:
        raise HTTPException(status_code=404, detail="No playbook found for this lead.")
    return row


GIFT_REQ_KEYS = ("return_gifts", "packaging", "return_gift_tags")


def _gift_bill_total(requirements: dict) -> float:
    """2026-10-02, per Shruti — Return Gifts (+ packaging / thank-you tags)
    are billed SEPARATELY from the event: stock check first, then a
    separate payment link. This is that separate bill, at the sales quote
    (MRP when nothing was negotiated) — the same Return Gifts block
    listBreakdown() shows under the event table in sales-leads.html."""
    return _mrp_total(requirements, [], None, part="gifts")


def _mrp_total(requirements: dict, activities: list, kids_count: Optional[int], part: str = "event") -> float:
    """The Grand Total at MRP (part="event") or the separately-billed Return
    Gifts total (part="gifts") — see _list_breakdown() below, which is the
    line-by-line version this sums. 2026-10-02, per Shruti: "by default,
    make ... sales quote equal to the grand total" — this is that default."""
    b = _list_breakdown(requirements, activities, kids_count)
    return b["gift_total"] if part == "gifts" else b["total"]


def _list_breakdown(requirements: dict, activities: list, kids_count: Optional[int]) -> dict:
    """Python twin of listBreakdown() in sales-leads.html — every selected
    service as a line with its list price (MRP) and the sales quote. Each
    selected service counts at its catalogue price; Host = next tier up from
    the quote (quote itself above all tiers); a line with no list price
    counts at its quote. Keep the two in step if either changes.

    Returns {"items", "gift_items", "total", "quote_total", "gift_total",
    "gift_mrp"}. Each line is {"key", "label", "mrp", "quote", "no_mrp"}
    (activities also carry "activity", "flat", "unit", "qty"). Event lines
    sum at MRP into "total" (the Grand Total); Return Gifts (+ packaging /
    thank-you tags) are billed SEPARATELY (2026-10-02) — they go in
    gift_items and sum at the quote into "gift_total".
    Refactored out of _mrp_total() on 2026-10-03 so the quotation PDF can
    itemise exactly what the page's breakup shows; totals are unchanged."""
    C = _build_catalogue()
    reqs = requirements or {}
    kids = kids_count or 1

    def num(v):
        try:
            return None if v in (None, "") else float(v)
        except (TypeError, ValueError):
            return None

    def cat_price(lst, key, val):
        for o in lst or []:
            if o and o.get(key) == val and o.get("price") is not None:
                return float(o["price"])
        return None

    def sel(k):
        r = reqs.get(k)
        return r if isinstance(r, dict) else {}

    def on(r):
        return bool(r.get("selected")) and r.get("selected") != "No"

    items: list = []
    gift_items: list = []
    in_gifts = False

    def line(key, label, quoted, mrp, **extra):
        # mrp None -> no list price: the quote counts as the MRP.
        q = num(quoted)
        m = (q or 0.0) if mrp is None else float(mrp)
        entry = {"key": key, "label": label, "mrp": m, "no_mrp": mrp is None,
                 "quote": m if q is None else q}
        entry.update(extra)
        (gift_items if in_gifts else items).append(entry)

    gifts = sel("return_gifts").get("selected_gifts") or []
    gift_qty = sum(int(num(g.get("quantity")) or 0) for g in gifts) if gifts else int(num(sel("return_gifts").get("quantity")) or 0)

    d = sel("decor")
    if on(d) or num(d.get("cost")) is not None:
        # A named design with its own price (e.g. Sustainable LED Decor ₹30,000,
        # Katseye Signature) beats the tier's shared price (2026-10-08).
        from catalogue_data import decor_options as _dopts
        _own = next((o["price"] for o in _dopts() if o["theme"] and o["theme"] == (d.get("theme_name") or "").strip()
                     and o["tier"] == d.get("selected")), None)
        line("decor", "Decor", d.get("cost"), _own if _own is not None else cat_price(C["decor_tiers"], "name", d.get("selected")))
    for a in d.get("addons") or []:   # decor add-ons (2026-10-24)
        if a and a.get("name"):
            _cp = cat_price(DECOR_ADDONS, "name", a.get("name"))
            if a.get("name") == "Harry Potter Table Setup":
                from catalogue_data import hp_table_price
                _cp = hp_table_price(kids_count)
            line("decor_addon", a.get("name"), a.get("price"), _cp)
    h = sel("host")
    spy_by = spy_host_included_by(activities)
    if num(h.get("cost")) is not None:
        tier = host_tier_for_quote(h.get("cost"))
        line("host", "Host", h.get("cost"), HOST_TIER_PRICES.get(tier) if tier else None, tier=tier)
    elif spy_by:
        # A spy activity brings a Signature host at no extra cost (2026-10-05).
        # A typed Host quote (an upgrade) replaces this with a normal line.
        items.append({"key": "host", "label": f"Host: {SPY_INCLUDED_HOST_TIER} (included with {spy_by})",
                      "mrp": 0.0, "quote": 0.0, "no_mrp": False, "tier": SPY_INCLUDED_HOST_TIER,
                      "included_with": spy_by})
    m = sel("music")
    if on(m) or num(m.get("cost")) is not None:
        line("music", "Music", m.get("cost"), cat_price(C["music"], "name", m.get("selected")))
    for a in m.get("addons") or []:
        if a and a.get("name"):
            line("music_addon", a.get("name"), a.get("price"), cat_price(C["music_addons"], "name", a.get("name")))
    ph = sel("photographer")
    if on(ph) or num(ph.get("cost")) is not None:
        line("photographer", "Photographer", ph.get("cost"), cat_price(C["photographer"], "name", ph.get("selected")))
    ei = sel("einvite_type")
    if on(ei) or num(ei.get("cost")) is not None:
        line("einvite_type", "E-Invite", ei.get("cost"), cat_price(C["einvite_type"], "name", ei.get("selected")))
    sd = sel("save_the_date")
    if sd.get("selected") == "Yes":
        line("save_the_date", "Save the Date", sd.get("cost"), C.get("save_the_date_price"))
    pt = sel("pinata_type")
    if on(pt) or num(pt.get("cost")) is not None:
        line("pinata_type", "Pinata", pt.get("cost"), cat_price(C["pinata_type"], "name", pt.get("selected")))
    pb = sel("pinata_bags")
    if pb.get("selected") == "Yes":
        line("pinata_bags", f"Pinata bags ({kids})", pb.get("cost"), (C["pinata_bags"].get("unit_price") or 0) * kids)
    in_gifts = True
    rg = sel("return_gifts")
    if gifts or num(rg.get("cost")) is not None:
        mrp = None
        if gifts:
            mrp = 0.0
            for g in gifts:
                p = cat_price(C["return_gifts_catalogue"], "name", g.get("name"))
                mrp += (p if p else (num(g.get("price")) or 0)) * (num(g.get("quantity")) or 0)   # MRP 0 = price on request -> sales price
        line("return_gifts", f"Return gifts ({gift_qty})" if gift_qty else "Return gifts", rg.get("cost"), mrp)
    pk = sel("packaging")
    if pk.get("selected") and pk.get("selected") != "None":
        unit = cat_price([{"name": o["label"], "price": o["price"]} for o in C["packaging"]], "name", pk.get("selected"))
        line("packaging", f"Packaging: {pk.get('selected')}", pk.get("cost"), unit * gift_qty if unit is not None else None)
    tg = sel("return_gift_tags")
    if tg.get("selected") == "Yes":
        gt = C["return_gift_tags"]
        line("return_gift_tags", "Return gift tags", tg.get("cost"), max(gt.get("min_qty") or 15, gift_qty) * (gt.get("unit_price") or 10))
    in_gifts = False
    # Tables & chairs on rent (2026-10-25) — no list price, the quote is billed.
    rent = sel("rentals")
    if num(rent.get("cost")) is not None or num(rent.get("tables")) or num(rent.get("chairs")) or num(rent.get("kids_chairs")):
        desc = rental_desc(rent)
        line("rentals", "Tables & chairs on rent" + (f" — {desc}" if desc else ""), rent.get("cost"), None)
    pinv = sel("physical_invites")
    if num(pinv.get("cost")) is not None or num(pinv.get("qty")):
        q = num(pinv.get("qty"))
        line("physical_invites", "Physical invites" + (f" — {int(q)} printed" if q else ""), pinv.get("cost"), None)
    known = {"decor", "host", "music", "photographer", "einvite_type", "save_the_date", "pinata_type",
             "pinata_bags", "return_gifts", "packaging", "return_gift_tags", "rentals", "physical_invites"}
    for k, r in reqs.items():
        if k not in known and isinstance(r, dict) and num(r.get("cost")):
            line(k, k.replace("_", " ").capitalize(), r.get("cost"), None)
    for a in activities or []:
        if not a or not a.get("name"):
            continue
        cat_a = next((x for x in C["activities"] if (a.get("id") and x["id"] == a.get("id")) or x["name"] == a.get("name")), None)
        flat = bool(cat_a["flat"]) if cat_a else bool(a.get("flat"))
        q_unit = num(a.get("price"))
        # Price-on-request activities (catalogue price 0) count at the price
        # the sales person typed in; unpriced they stay at 0 (2026-10-03).
        c_unit = float(cat_a["price"]) if cat_a and cat_a.get("price") else q_unit
        # Per-activity kids count (2026-10-05, per Shruti — e.g. spy for 70 of
        # 80 kids, slime for 10): a.qty when set, else the party's # Kids.
        try:
            own_qty = None if a.get("qty") in (None, "") else int(float(a.get("qty")))
        except (TypeError, ValueError):
            own_qty = None
        mult = 1 if flat else (own_qty if own_qty is not None else kids)
        # Sports Engagement: price by headcount band (2026-10-17). A quote equal
        # to the old flat catalogue figure means nobody changed it.
        band = banded_activity_price(a.get("id") or a.get("name"), own_qty if own_qty is not None else kids) \
            or banded_activity_price(a.get("name"), own_qty if own_qty is not None else kids)
        if band:
            if q_unit is not None and cat_a and cat_a.get("price") and q_unit == float(cat_a["price"]):
                q_unit = None
            # Spy hunt minimum (2026-12-12): a per-child quote stays per child
            if q_unit is not None and q_unit < 5000 and str(a.get("name") or "").startswith("Spy Treasure Hunt"):
                q_unit = q_unit * (own_qty if own_qty is not None else kids)
            flat, mult, c_unit = True, 1, band
        items.append({
            "key": "activity", "label": a.get("name"), "no_mrp": False,
            "mrp": (c_unit or 0) * mult, "quote": ((c_unit or 0) if q_unit is None else q_unit) * mult,
            "activity": a, "flat": flat, "unit": c_unit or 0, "qty": mult,
        })

    r2 = lambda v: round(v, 2)
    return {
        "items": items, "gift_items": gift_items,
        "total": r2(sum(i["mrp"] for i in items)),
        "quote_total": r2(sum(i["quote"] for i in items)),
        "gift_total": r2(sum(i["quote"] for i in gift_items)),
        "gift_mrp": r2(sum(i["mrp"] for i in gift_items)),
    }


def _estimate_total(requirements: dict, activities: list, kids_count: Optional[int]) -> float:
    total = 0.0
    for k, r in (requirements or {}).items():
        if k in GIFT_REQ_KEYS:
            continue   # Return gifts are billed separately (2026-10-02)
        if isinstance(r, dict) and r.get("cost") is not None:
            try:
                total += float(r["cost"])
            except (TypeError, ValueError):
                pass
        if isinstance(r, dict):
            for addon in (r.get("addons") or []):
                try:
                    total += float(addon.get("price") or 0)
                except (TypeError, ValueError):
                    pass
    for a in (activities or []):
        try:
            price = float(a.get("price") or 0)
        except (TypeError, ValueError):
            price = 0
        try:
            qty = None if a.get("qty") in (None, "") else float(a.get("qty"))
        except (TypeError, ValueError):
            qty = None
        band = banded_activity_price(a.get("id") or a.get("name"), qty if qty is not None else kids_count) \
            or banded_activity_price(a.get("name"), qty if qty is not None else kids_count)
        if band and (not price or price == engagement_from_price(a.get("id") or a.get("name")) or price == engagement_from_price(a.get("name"))
                     or (str(a.get("name") or "").startswith("Spy Treasure Hunt") and price == 1500)):
            total += band
        elif a.get("flat"):
            total += price
        else:
            total += price * (qty if qty is not None else (kids_count or 1))
    return round(total, 2)


# ─── "completely blank" leads (2026-09-21, per Shruti) ───────────────────────
# "+ Register a lead" creates the row straight away, so a stray click leaves an
# empty lead behind. A lead may be deleted ONLY while nothing at all has been
# filled in — the check runs on the server, so a real lead can never be removed
# through this, whatever the page says.

def _has_content(v) -> bool:
    """True if a value holds anything a person could have entered. Numbers count
    (a typed 0 is still an entry) — callers that store a computed 0 (e.g.
    client_budget, which _full_detail keeps mirrored to the running estimate)
    handle that themselves."""
    if v is None or v is False:
        return False
    if isinstance(v, str):
        return v.strip() != ""
    if isinstance(v, dict):
        return any(_has_content(x) for x in v.values())
    if isinstance(v, (list, tuple)):
        return any(_has_content(x) for x in v)
    return True


def _json_val(v):
    if isinstance(v, (str, bytes)):
        try:
            return json.loads(v)
        except ValueError:
            return v
    return v


def _is_blank_sheet(lead, pb) -> bool:
    lead, pb = dict(lead or {}), dict(pb or {})
    if not lead or not pb:
        return False
    if lead.get("is_booking") or lead.get("status") != "New":
        return False
    name = (lead.get("parent_name") or "").strip()
    if name and name != "New Sales Lead":
        return False
    # every field a salesperson can type into on the leads side
    for col in ("phone", "child_names", "child_ages", "child_genders", "event_date", "event_time",
                "venue", "theme", "kids_count", "email", "payment_method",
                "non_convert_reason", "non_convert_reason_other", "order_id", "converted_on"):
        if _has_content(lead.get(col)):
            return False
    # money columns: the page keeps client_budget mirrored to the running estimate
    # (0 when nothing is picked), so only a NON-zero amount counts as content.
    for col in ("client_budget", "order_advance"):
        v = lead.get(col)
        if v is not None and float(v) != 0:
            return False
    # …and on the playbook side
    if pb.get("playbook_stage") != "sales_intake" or pb.get("sent_to_ops_by") or pb.get("ops_ready_by"):
        return False
    for col in PLAYBOOK_SCALAR_FIELDS:
        if _has_content(pb.get(col)):
            return False
    for col in ("requirements", "activities", "new_activity_suggestions", "event_schedule", "call_log"):
        if _has_content(_json_val(pb.get(col))):
            return False
    return True


# ─── Call log (2026-10-07, per Shruti) ──────────────────────────────────────
# Replaces the sales team's Google Sheet columns: call date (+ first call),
# disposition, follow-up date/time, remarks — one entry per call.
CALL_DISPOSITIONS = ["Answered", "Unanswered", "Follow-up required", "Wrong number"]   # "Answered" added 2026-10-17   # "Call back later" renamed 2026-10-16 (migration 062)


def _clean_call_log(entries: list, by: str) -> list:
    out = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        date_s = str(e.get("date") or "").strip()[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_s):
            raise HTTPException(status_code=400, detail="Each call needs a call date.")
        disp = (e.get("disposition") or "").strip() or None
        if disp == "Call back later":   # old label (an open page from before the rename)
            disp = "Follow-up required"
        if disp and disp not in CALL_DISPOSITIONS:
            raise HTTPException(status_code=400, detail=f"Disposition must be one of {', '.join(CALL_DISPOSITIONS)}.")
        fu = str(e.get("followup_at") or "").strip()[:16] or None
        if fu and not re.fullmatch(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?", fu):
            raise HTTPException(status_code=400, detail="Follow-up must be a date and time.")
        out.append({
            "id": str(e.get("id") or "")[:40] or f"c{len(out) + 1}",
            "date": date_s,
            # Time of the call, HH:MM (2026-10-19) — defaults to "now" on the page.
            "time": (lambda t: t if re.fullmatch(r"\d{2}:\d{2}", t) else None)(str(e.get("time") or "").strip()[:5]),
            "first_call": bool(e.get("first_call")),
            "disposition": disp, "followup_at": fu,
            "remarks": (str(e.get("remarks") or "").strip()[:2000]) or None,
            "by": (str(e.get("by") or by or "").strip()[:80]) or None,
            "at": str(e.get("at") or "")[:30] or None,
        })
    return out


def _call_summary(call_log) -> dict:
    """Latest call (by call date, then entry time) and its follow-up."""
    calls = _json_val(call_log) or []
    calls = [c for c in calls if isinstance(c, dict) and c.get("date")]
    if not calls:
        return {"calls": 0, "last_call_date": None, "last_call_time": None, "last_disposition": None, "next_followup": None}
    ordered = sorted(calls, key=lambda c: (c.get("date") or "", c.get("time") or "", c.get("at") or ""))
    last = ordered[-1]
    # The most recently set follow-up (a later call without one keeps it).
    fu = next((c.get("followup_at") for c in reversed(ordered) if c.get("followup_at")), None)
    return {"calls": len(calls), "last_call_date": last.get("date"), "last_call_time": last.get("time"),
            "last_disposition": last.get("disposition"), "next_followup": fu}


async def _full_detail(lead_row) -> dict:
    lead = dict(lead_row)
    pb_row = await database.fetch_one("SELECT * FROM lead_sales_playbook WHERE lead_id = :id", values={"id": lead["lead_id"]})
    pb = dict(pb_row) if pb_row else {}

    reqs = pb.get("requirements")
    reqs = json.loads(reqs) if isinstance(reqs, str) else (reqs or {})
    acts = pb.get("activities")
    acts = json.loads(acts) if isinstance(acts, str) else (acts or [])
    sugg = pb.get("new_activity_suggestions")
    sugg = json.loads(sugg) if isinstance(sugg, str) else (sugg or [])
    sched = pb.get("event_schedule")
    sched = json.loads(sched) if isinstance(sched, str) else (sched or [])
    calls = pb.get("call_log")
    calls = json.loads(calls) if isinstance(calls, str) else (calls or [])

    log_rows = []
    if pb.get("id"):
        log_rows = await database.fetch_all(
            "SELECT actor, action, detail, created_at FROM lead_sales_playbook_log WHERE playbook_id = :pid ORDER BY created_at DESC LIMIT 40",
            values={"pid": pb["id"]},
        )

    # 2026-09-17, per Shruti — "leads from sales module also tie into the
    # dashboard". They already did for lead/booking COUNTS (dashboard.py's
    # queries have no lead_origin filter), but revenue was invisible for any
    # sales lead that hadn't been confirmed yet: every dashboard revenue
    # figure (Weekly trend, Monthly Realized/Booked/Potential) reads
    # leads.client_budget, and confirm_booking() below is the ONLY place
    # that ever wrote it for a sales-module lead — so a warm, in-progress
    # sales lead's running total (decor + host + gifts + ... picked so far)
    # never reached client_budget, and showed up as ₹0 everywhere,
    # including the new potential-revenue-by-rep table. Keeping
    # client_budget mirrored to the live estimate here — the one chokepoint
    # every read AND every save path already returns through — fixes that
    # for every consumer at once, without touching each save endpoint
    # individually. Stops once a lead is a confirmed booking, so it never
    # overwrites the final Grand Total a sales rep deliberately typed in at
    # confirm-booking time.
    estimated_total = _estimate_total(reqs, acts, lead.get("kids_count"))
    # 2026-10-02, per Shruti — "by default, make revenue potential/sales
    # quote equal to the grand total": the auto-filled figure is now the
    # Grand Total at MRP (_mrp_total — what the page shows as Grand Total),
    # no longer the sum of typed quotes. Still stops the moment a rep types
    # their own Sales Quote (client_budget_manual).
    # 2026-10-05, per Shruti: the default is now the SUM OF THE QUOTED
    # PRICES (e.g. Spy at the ₹900/child she typed, not the ₹1,500 list
    # price), so the Sales Quote follows each line's quote; Grand Total
    # stays at MRP and the gap shows as the discount.
    default_quote = _list_breakdown(reqs, acts, lead.get("kids_count"))["quote_total"]
    # A typed Sales Quote only stands as an ADDITIONAL discount — i.e. when
    # it's below the sum of the line quotes (2026-10-05, per Shruti: "user
    # can still choose to give more discount by editing the figure"). One at
    # or above that sum (e.g. the old MRP default saved before this change)
    # goes back to following the line quotes.
    # 2026-10-05, per Shruti (booking: sales showed ₹64,500 off, the booking
    # only ₹8,500 — its agreed total was still the old ₹1,85,000): the same
    # rule now applies to a converted booking too, and a change re-syncs the
    # booking's discount so its Grand Total = this Sales Quote.
    stored_budget = float(lead["client_budget"]) if lead.get("client_budget") is not None else None
    manual = bool(lead.get("client_budget_manual"))
    if manual and (stored_budget is None or stored_budget >= default_quote - 0.005):
        manual = False
    if not manual and (stored_budget is None or abs(stored_budget - default_quote) > 0.005 or lead.get("client_budget_manual")):
        await database.execute(
            "UPDATE leads SET client_budget = :v, client_budget_manual = FALSE WHERE lead_id = :id",
            values={"v": default_quote, "id": lead["lead_id"]},
        )
        lead["client_budget"] = default_quote
        lead["client_budget_manual"] = False
        # 2026-11-03, per Shruti: once converted, the sales panel is the record
        # of what was pitched — nothing flows to the booking any more; all live
        # changes are made on the booking page.

    out = {
        "lead_id": lead["lead_id"],
        "party_token": __import__("routers.party_page", fromlist=["party_token"]).party_token(lead["lead_id"]),   # 2026-12-14
        "client_name": lead.get("parent_name"),
        # 2026-10-12 — where the lead came from (Instagram ads via AiSensy).
        "lead_source": lead.get("lead_source"),
        "lead_source_platform": lead.get("lead_source_platform"),
        "ad_shown": lead.get("ad_shown"),
        "ad_source_url": lead.get("ad_source_url"),
        "lead_generated_at": _to_ist_str(lead.get("lead_generated_at")),
        # Lead date & time, editable (2026-10-19, per Shruti): when the lead was
        # actually generated (AiSensy / sheet / manual). Defaults to when it was
        # created in the system, which stays as its own read-only timestamp.
        "lead_generated_input": ((lead.get("lead_generated_at") or pb.get("created_at")) + IST_OFFSET).strftime("%Y-%m-%dT%H:%M")
                                if (lead.get("lead_generated_at") or pb.get("created_at")) else None,
        "occasion": lead.get("occasion"),
        "lead_highlights": lead.get("lead_highlights"),
        "past_customer_note": lead.get("past_customer_note"),
        # 2026-10-15 — old leads import: earlier conversations + month-only dates.
        "earlier_conversations": lead.get("earlier_conversations"),
        "date_precision": lead.get("date_precision"),
        "show_from": str(lead["show_from"]) if lead.get("show_from") else None,
        "hidden_from_team": bool(lead.get("hidden_from_team")),
        "mobile": lead.get("phone"),
        "child_name": lead.get("child_names"),
        "child_age": lead.get("child_ages"),
        "child_gender": lead.get("child_genders"),
        "child_birth_date": (str(lead.get("child_dobs") or "").split(",")[0].strip() or None),
        "event_date": str(lead["event_date"]) if lead.get("event_date") else None,
        "event_start_time": lead.get("event_time"),
        "venue": lead.get("venue"),
        "venue_maps_link": lead.get("venue_maps_link"),
        "theme": lead.get("theme"),
        "kids_count": lead.get("kids_count"),
        "sales_lead_name": lead.get("event_sales_lead"),
        "status": lead.get("status"),
        "is_booking": bool(lead.get("is_booking")),
        "is_blank": _is_blank_sheet(lead, pb),
        "non_convert_reason": lead.get("non_convert_reason"),
        "non_convert_reason_other": lead.get("non_convert_reason_other"),
        "client_budget": float(lead["client_budget"]) if lead.get("client_budget") is not None else None,
        "client_budget_manual": bool(lead.get("client_budget_manual")),
        "email": lead.get("email"),
        "order_advance": float(lead["order_advance"]) if lead.get("order_advance") is not None else None,
        "payment_method": lead.get("payment_method"),

        "event_end_time": pb.get("event_end_time"),
        "venue_handover_time": pb.get("venue_handover_time"),
        "packup_time": pb.get("packup_time"),
        "packup_strict": pb.get("packup_strict"),
        "venue_type": pb.get("venue_type"),
        "terms_conditions": pb.get("terms_conditions"),
        "requirements": reqs,
        "activities": acts,
        "new_activity_suggestions": sugg,
        "event_schedule": sched,
        "call_log": calls,
        "call_dispositions": CALL_DISPOSITIONS,
        "notes_special_instructions": pb.get("notes_special_instructions"),
        "notes_changes_updates": pb.get("notes_changes_updates"),
        "volunteers_general": pb.get("volunteers_general"),
        "lead_volunteer": pb.get("lead_volunteer"),
        "decor_assigned_to": pb.get("decor_assigned_to"),
        "music_assigned_to": pb.get("music_assigned_to"),
        "ops_lead_name": pb.get("ops_lead_name"),
        "post_event_missing_items": pb.get("post_event_missing_items"),
        "post_event_client_feedback": pb.get("post_event_client_feedback"),
        "post_event_internal_notes": pb.get("post_event_internal_notes"),

        "playbook_stage": pb.get("playbook_stage"),
        "sent_to_ops_by": pb.get("sent_to_ops_by"),
        "sent_to_ops_at": _to_ist_str(pb.get("sent_to_ops_at")),
        "ops_ready_by": pb.get("ops_ready_by"),
        "ops_ready_at": _to_ist_str(pb.get("ops_ready_at")),

        "created_by": pb.get("created_by"),
        "created_at": _to_ist_str(pb.get("created_at")),
        "updated_by": pb.get("updated_by"),
        "updated_at": _to_ist_str(pb.get("updated_at")),

        "estimated_total": estimated_total,
        # Return gifts — billed separately from the event (2026-10-02).
        "gift_bill_total": _gift_bill_total(reqs),
        "gift_order": _gift_order_payload(
            lead, {}, {"gift_total": _gift_bill_total(reqs) or None, "gift_items": []}
        ) if lead.get("gift_order_status") else None,

        "activity_log": [
            {"actor": r["actor"], "action": r["action"], "detail": r["detail"], "at": _to_ist_str(r["created_at"])}
            for r in log_rows
        ],
    }
    return out


# ─── list / create ──────────────────────────────────────────────────────────

# ── WSR Repeat leads (2026-10-12, per Shruti) ────────────────────────────────
# Past customers of the Wondershop retail store, loaded once from the store's
# purchase history. Each lead shows up in the sales list on its show_from date
# (2 months before the birthday / party, 3 months for a 1st, 5th or 10th
# birthday) — so the team only ever sees what's coming up, not all of them.
WSR_REPEAT_SOURCE = "WSR Repeat"
MILESTONE_AGES = (1, 5, 10)
VISIBLE_TO_TEAM_SQL = "({t}show_from IS NULL OR {t}show_from <= CURRENT_DATE) AND NOT COALESCE({t}hidden_from_team, FALSE)"


ROLL_SKIP_STATUSES = ("DND", "Did not Enquire", "Cancelled")


async def _roll_wsr_repeat_leads():
    """Next-year re-engagement, run whenever the sales list loads.

    1. Every Sales-module LEAD (uploaded or registered by the team, Instagram
       ad leads too) whose event date passed a week ago without a booking
       comes back next year: date +1 year, child's age +1, status
       "Re-engage later", shown under "Upcoming birthday" 90 days ahead (3
       months for a month-only date). DND / Did not Enquire / Cancelled leads
       are left alone. (2026-10-16, per Shruti — Not Interested rolls over too.)
    2. Every BOOKING (completed or cancelled) a week after its party gets a
       new lead for the child's next birthday — see _next_year_from_bookings()."""
    try:
        for _ in range(4):   # a lead several years old moves one year per pass
            n = await database.execute(
                """UPDATE leads SET
                     event_date = (event_date + INTERVAL '1 year')::date,
                     child_ages = CASE WHEN child_ages ~ '^[0-9]+$' THEN (child_ages::int + 1)::text ELSE child_ages END,
                     show_from = CASE WHEN date_precision = 'month'
                                      THEN ((event_date + INTERVAL '1 year') - INTERVAL '3 months')::date
                                      ELSE (event_date + INTERVAL '1 year')::date - 90 END,
                     status = 'Re-engage later'
                   WHERE lead_origin = 'sales_module' AND is_booking = FALSE
                     AND event_date IS NOT NULL
                     AND (CASE WHEN date_precision = 'month' THEN (event_date + INTERVAL '1 month')::date ELSE event_date END)
                         < CURRENT_DATE - 7
                     AND status NOT IN ('DND', 'Did not Enquire', 'Cancelled')
                     -- 2026-10-17 fix: never roll a lead the team is working on.
                     -- Without this, a lead whose (old) event date had passed was
                     -- flipped back to "Re-engage later" on every list load, so a
                     -- status the team had just set seemed not to save.
                     AND NOT EXISTS (SELECT 1 FROM booking_change_log c
                                     WHERE c.lead_id = leads.lead_id AND c.field_key = 'status'
                                       AND c.changed_at > NOW() - INTERVAL '30 days')
                     AND NOT EXISTS (SELECT 1 FROM lead_sales_playbook p
                                     WHERE p.lead_id = leads.lead_id AND jsonb_typeof(p.call_log) = 'array'
                                       AND EXISTS (SELECT 1 FROM jsonb_array_elements(p.call_log) e
                                                   WHERE e->>'date' >= to_char(CURRENT_DATE - 30, 'YYYY-MM-DD')
                                                      -- or a follow-up still to come (2026-10-17)
                                                      OR e->>'followup_at' >= to_char(CURRENT_DATE, 'YYYY-MM-DD')))
                   RETURNING lead_id"""
            )
            if not n:
                break
    except Exception:
        logger.exception("Scheduled leads: couldn't roll past leads over to next year")
    try:
        await _next_year_from_bookings()
    except Exception:
        logger.exception("Next-year leads from bookings failed")


def _next_birthday(d: date) -> date:
    today = date.today()
    y = today.year if (d.month, d.day) >= (today.month, today.day) else today.year + 1
    try:
        return d.replace(year=y)
    except ValueError:      # 29 Feb
        return date(y, 2, 28)


async def _next_year_from_bookings():
    """A week after a booking's party (completed OR cancelled), create one lead
    for the child's next birthday: same parent / phone / child (age +1),
    status "Re-engage later", BOOKED BEFORE (+ HIGH SPENDER at Rs 40,000+), and
    a summary of the booking in Earlier conversations. Plus a Christmas pitch
    lead for high spenders. Created once per booking (source_booking_id).
    Skipped as a duplicate when: a cancelled booking has another booking for
    the same phone within 45 days, or the phone already has an open lead
    around that next birthday."""
    rows = await database.fetch_all(
        """SELECT b.* FROM leads b
           WHERE b.is_booking = TRUE AND b.event_date IS NOT NULL AND b.event_date < CURRENT_DATE - 7
             AND COALESCE(b.phone, '') <> ''
             AND NOT COALESCE(b.next_year_done, FALSE)
           ORDER BY b.event_date"""
    )
    for b in rows:
        b = dict(b)
        ph = re.sub(r"[^0-9]", "", b["phone"] or "")[-10:]
        cancelled = (b.get("status") or "") == "Cancelled"
        if cancelled:
            dup = await database.fetch_val(
                """SELECT 1 FROM leads o WHERE o.is_booking = TRUE AND o.lead_id <> :id AND COALESCE(o.status,'') <> 'Cancelled'
                     AND RIGHT(regexp_replace(o.phone, '[^0-9]', '', 'g'), 10) = :ph
                     AND o.event_date BETWEEN CAST(:d AS DATE) - 45 AND CAST(:d AS DATE) + 45 LIMIT 1""",
                values={"id": b["lead_id"], "ph": ph, "d": b["event_date"]})
            if dup:
                await _mark_booking_done(b, "duplicate cancelled booking")
                continue
        nxt = _next_birthday(b["event_date"])
        open_lead = await database.fetch_val(
            """SELECT lead_id FROM leads o WHERE o.is_booking = FALSE AND o.lead_origin = 'sales_module'
                 AND RIGHT(regexp_replace(o.phone, '[^0-9]', '', 'g'), 10) = :ph
                 AND COALESCE(o.occasion, 'Birthday') = 'Birthday'
                 AND o.event_date BETWEEN CAST(:d AS DATE) - 60 AND CAST(:d AS DATE) + 60 LIMIT 1""",
            values={"ph": ph, "d": nxt})
        total = b.get("client_budget") if b.get("client_budget") is not None else b.get("order_grand_total")
        total = float(total or 0)
        hl = "PAST CUSTOMER" + (", HIGH SPENDER" if total >= 40000 else "")
        age = b.get("child_ages")
        if age and re.fullmatch(r"\s*\d{1,2}\s*", str(age)):
            age = str(int(age) + (nxt.year - b["event_date"].year))
        bits = [f"Booking #{b['lead_id']} on {b['event_date'].strftime('%d %b %Y')}" + (" - CANCELLED" if cancelled else "")]
        for k, lab in (("theme", "Theme"), ("kids_count", "Kids"), ("venue", "Venue"), ("child_names", "Child"),
                       ("event_sales_lead", "Sales lead")):
            if b.get(k) not in (None, ""):
                bits.append(f"{lab}: {b[k]}")
        if total:
            bits.append(f"Total: Rs {total:,.0f}")
        summary = ("SUMMARY (booked with us): " if not cancelled else "SUMMARY (booking was cancelled): ") + " · ".join(bits)
        if open_lead:
            await database.execute(
                """UPDATE leads SET earlier_conversations = CONCAT_WS(E'\n\n', :s, earlier_conversations),
                     lead_highlights = COALESCE(NULLIF(lead_highlights, ''), :hl), source_booking_id = COALESCE(source_booking_id, :bid)
                   WHERE lead_id = :id""",
                values={"s": summary, "hl": hl, "bid": b["lead_id"], "id": open_lead})
            await _mark_booking_done(b)
            continue
        await _create_reengage_lead(b, ph, nxt, age, "Birthday", hl, summary)
        if total >= 40000 and not cancelled:
            xmas = date(date.today().year, 12, 20)
            if xmas < date.today():
                xmas = date(xmas.year + 1, 12, 20)
            has_xmas = await database.fetch_val(
                """SELECT 1 FROM leads o WHERE RIGHT(regexp_replace(o.phone, '[^0-9]', '', 'g'), 10) = :ph
                     AND o.occasion = 'Christmas party' AND o.event_date >= CURRENT_DATE LIMIT 1""", values={"ph": ph})
            if not has_xmas:
                await _create_reengage_lead(b, ph, xmas, None, "Christmas party", hl,
                                            f"Pitch a Christmas party - high-spending customer (booked about Rs {total:,.0f}).\n\n" + summary,
                                            link=False)
        await _mark_booking_done(b)


async def _mark_booking_done(b, why=None):
    await database.execute("UPDATE leads SET next_year_done = TRUE WHERE lead_id = :id", values={"id": b["lead_id"]})


async def _create_reengage_lead(b, ph, when, age, occasion, hl, summary, link=True):
    lead_id = await database.execute(
        """INSERT INTO leads
             (parent_name, phone, email, child_names, child_ages, child_genders, event_date, theme, venue,
              lead_origin, lead_source, status, is_booking, show_from, occasion, lead_highlights,
              earlier_conversations, date_precision, event_sales_lead, source_booking_id)
           VALUES
             (:parent_name, :phone, :email, :child_names, :child_ages, :child_genders, :event_date, :theme, :venue,
              'sales_module', :src, 'Re-engage later', FALSE, :show_from, :occasion, :hl,
              :conv, 'exact', :sl, :bid)
           RETURNING lead_id""",
        values={
            "parent_name": b.get("parent_name") or "(confirm)", "phone": ph, "email": b.get("email"),
            "child_names": b.get("child_names") if occasion == "Birthday" else None,
            "child_ages": age if occasion == "Birthday" else None,
            "child_genders": b.get("child_genders") if occasion == "Birthday" else None,
            "event_date": when, "theme": None if occasion == "Birthday" else occasion,
            "venue": None, "src": b.get("lead_source") or ("Sales Team" if b.get("lead_origin") == "sales_module" else "Website"),
            "show_from": when - timedelta(days=90), "occasion": occasion, "hl": hl, "conv": summary,
            "sl": b.get("event_sales_lead"), "bid": b["lead_id"] if link else None,
        },
    )
    pid = await database.execute(
        "INSERT INTO lead_sales_playbook (lead_id, requirements, created_by) VALUES (:id, '{}', 'System') RETURNING id",
        values={"id": lead_id})
    await _log(pid, "System", "created", f"Next-year lead from booking #{b['lead_id']}")


class WsrRepeatLead(BaseModel):
    parent_name: str
    phone: str
    child_names: Optional[str] = None
    child_ages: Optional[str] = None
    event_date: str
    show_from: str
    occasion: str
    lead_highlights: Optional[str] = None
    past_customer_note: Optional[str] = None
    hidden_from_team: bool = False
    # 2026-10-15 — old leads import (same endpoint shape, more fields).
    child_genders: Optional[str] = None
    lead_source: Optional[str] = None
    lead_date: Optional[str] = None
    earlier_conversations: Optional[str] = None
    date_precision: Optional[str] = None


class WsrRepeatImport(BaseModel):
    created_by: str
    leads: List[WsrRepeatLead]


@router.post("/admin/wsr-repeat/import")
async def import_wsr_repeat(body: WsrRepeatImport, x_admin_password: Optional[str] = Header(None)):
    """One-time load of WSR Repeat leads (admin password only — not on the
    sales login's allow-list). Safe to re-run: a lead already loaded (same
    phone + occasion + child) is skipped, not duplicated."""
    _require_admin(x_admin_password)
    created, skipped = 0, 0
    for l in body.leads:
        exists = await database.fetch_val(
            """SELECT lead_id FROM leads WHERE lead_source = :src AND phone = :phone
                 AND occasion = :occ AND COALESCE(child_names, '') = COALESCE(:child, '')""",
            values={"src": WSR_REPEAT_SOURCE, "phone": l.phone.strip(), "occ": l.occasion, "child": l.child_names},
        )
        if exists:
            skipped += 1
            continue
        lead_id = await database.execute(
            """INSERT INTO leads
                 (parent_name, phone, child_names, child_ages, event_date, theme, lead_origin, lead_source,
                  status, is_booking, show_from, hidden_from_team, occasion, lead_highlights, past_customer_note)
               VALUES
                 (:parent_name, :phone, :child_names, :child_ages, :event_date, :theme, 'sales_module', :src,
                  'New', FALSE, :show_from, :hidden, :occasion, :hl, :note)
               RETURNING lead_id""",
            values={
                "parent_name": l.parent_name.strip(), "phone": l.phone.strip(),
                "child_names": l.child_names, "child_ages": l.child_ages,
                "event_date": _to_date(l.event_date), "show_from": _to_date(l.show_from),
                "theme": None if l.occasion == "Birthday" else l.occasion,
                "src": WSR_REPEAT_SOURCE, "hidden": l.hidden_from_team, "occasion": l.occasion,
                "hl": l.lead_highlights, "note": l.past_customer_note,
            },
        )
        playbook_id = await database.execute(
            "INSERT INTO lead_sales_playbook (lead_id, requirements, created_by) VALUES (:id, '{}', :by) RETURNING id",
            values={"id": lead_id, "by": body.created_by},
        )
        await _log(playbook_id, body.created_by, "created", "WSR Repeat import")
        created += 1
    return {"created": created, "skipped": skipped}


@router.post("/admin/old-leads/import")
async def import_old_leads(body: WsrRepeatImport, x_admin_password: Optional[str] = Header(None)):
    """One-time load of old / existing leads (Instagram, Wonderfest Feb 2026,
    Powai Rotary Christmas Stall 2025, Google) — 2026-10-15, per Shruti.
    Admin password only (not on the sales login's allow-list). Anyone whose
    phone is already in the Sales module before this load is skipped ("skip
    anyone already in the sales module"); re-running skips what was loaded."""
    _require_admin(x_admin_password)
    rows = await database.fetch_all(
        "SELECT DISTINCT RIGHT(regexp_replace(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) AS p "
        "FROM leads WHERE lead_origin = 'sales_module'")
    existing = {r["p"] for r in rows if r["p"]}
    created, skipped, skipped_phones = 0, 0, []
    for l in body.leads:
        ph = re.sub(r"[^0-9]", "", l.phone or "")[-10:]
        if ph in existing:
            skipped += 1
            skipped_phones.append(ph)
            continue
        lead_date = _to_date(l.lead_date) if l.lead_date else None
        lead_id = await database.execute(
            """INSERT INTO leads
                 (parent_name, phone, child_names, child_ages, child_genders, event_date, theme, lead_origin,
                  lead_source, status, is_booking, show_from, hidden_from_team, occasion, lead_highlights,
                  earlier_conversations, date_precision, lead_generated_at)
               VALUES
                 (:parent_name, :phone, :child_names, :child_ages, :child_genders, :event_date, :theme, 'sales_module',
                  :src, 'New', FALSE, :show_from, :hidden, :occasion, :hl, :conv, :prec, :lead_date)
               RETURNING lead_id""",
            values={
                "parent_name": (l.parent_name or "").strip() or "(confirm)", "phone": ph,
                "child_names": l.child_names, "child_ages": l.child_ages, "child_genders": l.child_genders,
                "event_date": _to_date(l.event_date), "show_from": _to_date(l.show_from),
                "theme": None if l.occasion == "Birthday" else l.occasion,
                "src": (l.lead_source or "").strip() or None, "hidden": l.hidden_from_team,
                "occasion": l.occasion, "hl": l.lead_highlights, "conv": l.earlier_conversations,
                "prec": l.date_precision if l.date_precision in ("exact", "month") else "exact",
                "lead_date": datetime.combine(lead_date, datetime.min.time()) if lead_date else None,
            },
        )
        playbook_id = await database.execute(
            "INSERT INTO lead_sales_playbook (lead_id, requirements, created_by) VALUES (:id, '{}', :by) RETURNING id",
            values={"id": lead_id, "by": body.created_by},
        )
        await _log(playbook_id, body.created_by, "created", "Old leads import")
        created += 1
    return {"created": created, "skipped_already_in_sales_module": skipped, "skipped_phones": sorted(set(skipped_phones))}


@router.get("/admin/sales-leads/check-phone")
async def check_phone(phone: str, exclude: Optional[int] = None, x_admin_password: Optional[str] = Header(None)):
    """2026-10-20, per Shruti — duplicate check when a lead's mobile is entered:
    every other lead / booking (any origin) with the same last 10 digits."""
    _require_admin(x_admin_password)
    p = re.sub(r"[^0-9]", "", phone or "")[-10:]
    if len(p) < 10:
        return {"matches": []}
    rows = await database.fetch_all(
        """SELECT lead_id, parent_name, child_names, status, is_booking, lead_origin, lead_source, event_date, event_sales_lead
           FROM leads
           WHERE RIGHT(regexp_replace(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = :p
             AND (CAST(:ex AS INTEGER) IS NULL OR lead_id <> :ex)
           ORDER BY lead_id DESC LIMIT 10""",
        values={"p": p, "ex": exclude})
    return {"matches": [{
        "lead_id": r["lead_id"], "name": r["parent_name"], "child": r["child_names"],
        "status": ("Booking" + (" (cancelled)" if r["status"] == "Cancelled" else "")) if r["is_booking"] else r["status"],
        "is_booking": bool(r["is_booking"]), "origin": r["lead_origin"], "source": r["lead_source"],
        "event_date": str(r["event_date"]) if r["event_date"] else None, "sales_lead": r["event_sales_lead"],
    } for r in rows]}


@router.get("/admin/sales-leads")
async def list_sheets(search: Optional[str] = None, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    await _roll_wsr_repeat_leads()
    # 2026-10-12 — WSR Repeat leads: only once their show_from date arrives,
    # and never the ones the owner has hidden.
    # 2026-10-16, per Shruti — "don't hide anything from the sales portal":
    # every lead is listed (show_from / hidden_from_team are no longer a
    # filter; show_from now only drives the "Due now" view in the page and
    # hidden_from_team shows as a "Do not call" tag).
    where = "l.lead_origin = 'sales_module'"
    values: Dict[str, Any] = {}
    if search:
        where += " AND (l.parent_name ILIKE :q OR l.phone ILIKE :q OR l.child_names ILIKE :q OR l.lead_source ILIKE :q)"
        values["q"] = f"%{search}%"
    rows = await database.fetch_all(
        f"""SELECT l.lead_id, l.parent_name, l.phone, l.event_date, l.is_booking, l.status,
                   l.child_ages, l.child_genders, l.client_budget, l.theme, l.venue, l.event_sales_lead,
                   p.id AS playbook_id, p.playbook_stage, p.created_by, p.created_at,
                   p.updated_by, p.updated_at, p.new_activity_suggestions, p.call_log,
                   l.lead_source, l.lead_source_platform, l.ad_shown, l.lead_generated_at,
                   l.occasion, l.lead_highlights, l.past_customer_note, l.child_names, l.date_precision, l.show_from, l.hidden_from_team
            FROM leads l
            JOIN lead_sales_playbook p ON p.lead_id = l.lead_id
            WHERE {where}
            ORDER BY p.updated_at DESC LIMIT 3000""",
        values=values,
    )
    # Cheap pre-filter on what the list query already has, then the full check
    # on those few rows only.
    cand = [r["lead_id"] for r in rows
            if not r["is_booking"] and r["status"] == "New" and r["playbook_stage"] == "sales_intake"
            and not (r["phone"] or "").strip() and not r["event_date"]
            and (r["parent_name"] or "").strip() in ("", "New Sales Lead")]
    blank_ids = set()
    if cand:
        lrows = await database.fetch_all("SELECT * FROM leads WHERE lead_id = ANY(:ids)", values={"ids": cand})
        prows = await database.fetch_all("SELECT * FROM lead_sales_playbook WHERE lead_id = ANY(:ids)", values={"ids": cand})
        pmap = {p["lead_id"]: p for p in prows}
        blank_ids = {l["lead_id"] for l in lrows if _is_blank_sheet(l, pmap.get(l["lead_id"]))}
    out = []
    for r in rows:
        d = dict(r)
        sugg = d.get("new_activity_suggestions")
        sugg = json.loads(sugg) if isinstance(sugg, str) else (sugg or [])
        out.append({
            "lead_id": d["lead_id"],
            "client_name": d["parent_name"],
            "mobile": d["phone"],
            "child_age": d["child_ages"],
            "child_gender": d["child_genders"],
            "event_date": str(d["event_date"]) if d["event_date"] else None,
            # 2026-09-22, per Shruti — "show Total Agreed with Client in the
            # table, rename the field to Revenue Potential." Same value as
            # leads.client_budget on the detail page (auto-estimated until a
            # rep locks in a real figure — see client_budget_manual), just
            # surfaced on the list too so a rep doesn't have to open every
            # row to see it. Renamed here rather than duplicated under both
            # names, since it's the same number either way.
            "revenue_potential": float(d["client_budget"]) if d["client_budget"] is not None else None,
            "theme": d.get("theme"), "venue": d.get("venue"), "sales_lead": d.get("event_sales_lead"),
            "is_booking": bool(d["is_booking"]),
            "is_blank": d["lead_id"] in blank_ids,
            **_call_summary(d.get("call_log")),
            "status": d["status"],
            "playbook_stage": d["playbook_stage"],
            "created_by": d["created_by"],
            "created_at": _to_ist_str(d.get("created_at")),
            "created_at_ts": _to_ts_ms(d.get("created_at")),
            "updated_by": d["updated_by"],
            "updated_at": _to_ist_str(d.get("updated_at")),
            "updated_at_ts": _to_ts_ms(d.get("updated_at")),
            "pending_activity_suggestions": len(sugg),
            # 2026-10-12 — Instagram ad leads (AiSensy): source + filter.
            "lead_source": d.get("lead_source"),
            "lead_source_platform": d.get("lead_source_platform"),
            "ad_shown": d.get("ad_shown"),
            "lead_generated_at": _to_ist_str(d.get("lead_generated_at")),
            "lead_generated_at_ts": _to_ts_ms(d.get("lead_generated_at")),
            # 2026-10-12 — WSR Repeat (past store customer) leads.
            "occasion": d.get("occasion"),
            "lead_highlights": d.get("lead_highlights"),
            "past_customer_note": d.get("past_customer_note"),
            "child_name": d.get("child_names"),
            "date_precision": d.get("date_precision"),
            "show_from": str(d["show_from"]) if d.get("show_from") else None,
            "hidden_from_team": bool(d.get("hidden_from_team")),
        })
    return {"sheets": out}


@router.post("/admin/sales-leads")
async def create_sheet(body: SheetIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    created_by = body.created_by.strip()
    if not created_by:
        raise HTTPException(status_code=400, detail="Your name is required to register a lead.")

    lead_values = {
        "parent_name": (body.client_name or "").strip() or "New Sales Lead",
        "phone": (body.mobile or "").strip(),
        "child_names": body.child_name,
        "child_ages": body.child_age,
        "child_genders": body.child_gender,
        "event_date": _to_date(body.event_date),
        "event_time": body.event_start_time,
        "venue": body.venue,
        "kids_count": body.kids_count,
        # 2026-10-02, per Shruti — "sales lead - by default add the name of
        # the person who has logged in, this can be edited". (Not counted as
        # content by _is_blank_sheet, so a stray "+ Register" stays deletable.)
        "event_sales_lead": (body.sales_lead_name or "").strip() or (body.created_by or "").strip() or None,
    }
    lead_id = await database.execute(
        """INSERT INTO leads
             (parent_name, phone, child_names, child_ages, child_genders, event_date, event_time,
              venue, kids_count, event_sales_lead, lead_origin, lead_source, status, is_booking, lead_generated_at)
           VALUES
             (:parent_name, :phone, :child_names, :child_ages, :child_genders, :event_date, :event_time,
              :venue, :kids_count, :event_sales_lead, 'sales_module', NULL, 'New', FALSE, NOW())
           RETURNING lead_id""",
        values=lead_values,
    )

    playbook_id = await database.execute(
        """INSERT INTO lead_sales_playbook
             (lead_id, requirements, event_end_time, venue_handover_time, packup_time,
              notes_special_instructions, notes_changes_updates, created_by)
           VALUES
             (:lead_id, :requirements, :event_end_time, :venue_handover_time, :packup_time,
              :notes_special_instructions, :notes_changes_updates, :created_by)
           RETURNING id""",
        values={
            "lead_id": lead_id,
            "requirements": json.dumps(body.requirements or {}),
            "event_end_time": body.event_end_time,
            "venue_handover_time": body.venue_handover_time,
            "packup_time": body.packup_time,
            "notes_special_instructions": body.notes_special_instructions,
            "notes_changes_updates": body.notes_changes_updates,
            "created_by": created_by,
        },
    )
    await _log(playbook_id, created_by, "created")
    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    return await _full_detail(lead_row)


@router.get("/admin/sales-leads/{lead_id}")
async def get_sheet(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    lead_row = await _get_lead_row(lead_id)
    return await _full_detail(lead_row)


class DeleteBlankIn(BaseModel):
    updated_by: str = ""


@router.post("/admin/sales-leads/{lead_id}/delete-blank")
async def delete_blank_sheet(lead_id: int, body: DeleteBlankIn, x_admin_password: Optional[str] = Header(None)):
    """Removes a lead that was registered by mistake — refuses (409) unless it is
    still completely blank. Nothing else can be deleted through this."""
    _require_admin(x_admin_password)
    lead_row = await _get_lead_row(lead_id)
    pb_row = await _get_playbook_row(lead_id)
    if not _is_blank_sheet(lead_row, pb_row):
        raise HTTPException(
            status_code=409,
            detail="This lead has details filled in, so it can't be deleted here. "
                   "Set its status to Not Interested instead if you no longer need it.",
        )
    try:
        async with database.transaction():
            # the edit-trail rows go with the playbook (ON DELETE CASCADE)
            await database.execute("DELETE FROM lead_sales_playbook WHERE lead_id = :id", values={"id": lead_id})
            await database.execute("DELETE FROM leads WHERE lead_id = :id AND lead_origin = 'sales_module'", values={"id": lead_id})
    except Exception as exc:  # something else still points at this lead — leave everything as it was
        logger.warning(f"Blank sales lead {lead_id} could not be deleted: {exc}")
        raise HTTPException(status_code=409, detail="This lead is linked to other records, so it can't be deleted.")
    logger.info(f"Blank sales lead #{lead_id} deleted by {(body.updated_by or 'someone').strip() or 'someone'}")
    return {"ok": True, "lead_id": lead_id}


# ─── update ──────────────────────────────────────────────────────────────

@router.patch("/admin/sales-leads/{lead_id}")
async def patch_sheet(lead_id: int, body: PatchIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    lead_row = await _get_lead_row(lead_id)
    pb_row = await _get_playbook_row(lead_id)
    by = body.updated_by.strip() or "Someone"

    lead_sets, lead_values = [], {"id": lead_id}
    pb_sets, pb_values = [], {"id": lead_id}
    changed = []

    for key, val in body.fields.items():
        if key == "lead_generated_at":   # "YYYY-MM-DDTHH:MM" in IST (2026-10-19)
            v = str(val or "").strip()[:16]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", v):
                raise HTTPException(status_code=400, detail="Lead date & time is needed.")
            dt = datetime.strptime(v, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone(IST_OFFSET))
            lead_sets.append("lead_generated_at = :lga")
            lead_values["lga"] = dt
            changed.append(key)
            continue
        if key in LEAD_FIELD_MAP:
            col = LEAD_FIELD_MAP[key]
            # Lead source: approved values only (2026-10-17, per Shruti).
            if key == "lead_source" and val not in (None, "") and str(val).strip() not in LEAD_SOURCES:
                raise HTTPException(status_code=400, detail="Pick a lead source from the list.")
            # `fields` is Dict[str, Any] with no per-key type coercion —
            # a value straight from a JS `<input type="number">` (whose
            # .value is always a string) was going straight into a raw
            # SQL UPDATE against an INTEGER column and failing Postgres's
            # type check with an unhandled 500. Confirmed live: PATCHing
            # kids_count="7" (string) 500'd, kids_count=7 (number) worked.
            # 2026-09-16, per Shruti: "#kids gets refreshed and that no.
            # is not updated in return gifts or activities" — this was the
            # actual cause (the frontend fix sends a real number now too;
            # this is defense-in-depth against the same bug recurring).
            if key in NUMERIC_LEAD_FIELDS and val is not None:
                try:
                    val = int(val)
                except (TypeError, ValueError):
                    raise HTTPException(status_code=400, detail=f"{key} must be a number")
            elif col == "event_date":
                val = _to_date(val)
            elif col == "child_dobs":
                val = _to_date(val).isoformat() if _to_date(val) else None
            elif col == "email":
                val = (str(val).strip().lower() or None) if val is not None else None
                if val and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", val):
                    raise HTTPException(status_code=400, detail="Please enter a valid email address.")
            elif key in NUMERIC_FLOAT_LEAD_FIELDS and val is not None:
                try:
                    val = float(val)
                except (TypeError, ValueError):
                    raise HTTPException(status_code=400, detail=f"{key} must be a number")
            lead_sets.append(f"{col} = :{col}")
            lead_values[col] = val
            changed.append(key)
            # A sales rep deliberately saving a Total Agreed with Client
            # figure (even null, to clear it) takes it out of the
            # live-estimate mirror in _full_detail() — see migration 035.
            if key == "client_budget":
                lead_sets.append("client_budget_manual = :cbm")
                lead_values["cbm"] = val is not None
        elif key in PLAYBOOK_SCALAR_FIELDS:
            pb_sets.append(f"{key} = :{key}")
            pb_values[key] = val
            changed.append(key)
            # Notes shared with the booking page (2026-10-12): if the booking
            # already has its own copy, keep it in step.
            if key in ("notes_special_instructions", "notes_changes_updates",
                       "post_event_missing_items", "post_event_client_feedback", "post_event_internal_notes"):
                try:
                    await database.execute(
                        "UPDATE booking_field_overrides SET customer_choice_override = :v "
                        "WHERE lead_id = :id AND field_key = :k",
                        values={"v": val, "id": lead_id, "k": key})
                except Exception:
                    logger.exception(f"Lead #{lead_id}: couldn't copy {key} to the booking page")

    if body.requirements:
        # 2026-09-16 — was "requirements || :req_patch::jsonb". SQLAlchemy's
        # text() bind-param parser (which `databases` compiles every raw
        # query through — see _build_query() in databases/core.py) doesn't
        # recognise a :name immediately followed by a Postgres :: cast; it
        # raised "This text() construct doesn't define a bound parameter
        # named 'req_patch'" on every call, an unhandled exception that
        # showed up in the browser as a bare "Failed to fetch" (same failure
        # shape as the missing-column bugs elsewhere in this app, which is
        # what made it look like the same root cause — it isn't). Verified
        # directly against the pinned sqlalchemy==2.0.30 from requirements.txt.
        # CAST(:x AS JSONB) is semantically identical and parses cleanly.
        pb_sets.append("requirements = requirements || CAST(:req_patch AS JSONB)")
        pb_values["req_patch"] = json.dumps(body.requirements)
        changed.extend(f"requirements.{k}" for k in body.requirements.keys())

    if body.event_schedule is not None:
        pb_sets.append("event_schedule = CAST(:sched AS JSONB)")
        pb_values["sched"] = json.dumps(body.event_schedule)
        changed.append("event_schedule")

    if body.call_log is not None:
        pb_sets.append("call_log = CAST(:calls AS JSONB)")
        pb_values["calls"] = json.dumps(_clean_call_log(body.call_log, by))
        changed.append("call_log")

    if body.activities is not None:
        pb_sets.append("activities = CAST(:acts AS JSONB)")
        pb_values["acts"] = json.dumps(body.activities)
        changed.append("activities")

    if lead_sets:
        await database.execute(f"UPDATE leads SET {', '.join(lead_sets)} WHERE lead_id = :id", values=lead_values)

    if pb_sets:
        pb_sets.append("updated_by = :by")
        pb_sets.append("updated_at = NOW()")
        pb_values["by"] = by
        await database.execute(f"UPDATE lead_sales_playbook SET {', '.join(pb_sets)} WHERE lead_id = :id", values=pb_values)
        await _log(pb_row["id"], by, "updated", detail=", ".join(changed) if changed else None)
    elif lead_sets:
        # lead-only change (e.g. client name) still needs to bump who/when on the playbook
        await database.execute(
            "UPDATE lead_sales_playbook SET updated_by = :by, updated_at = NOW() WHERE lead_id = :id",
            values={"id": lead_id, "by": by},
        )
        await _log(pb_row["id"], by, "updated", detail=", ".join(changed) if changed else None)

    # 2026-10-01, per Shruti — "remove confirm booking and send to ops
    # button ... let there be only 1 option to convert to booking." That
    # button was also how a CONFIRMED booking's billing got re-synced after
    # the agreed total changed; with it gone, saving Revenue Potential on a
    # booking re-syncs the booking's discount by itself.
    # (2026-11-03, per Shruti) no sync to the booking after conversion — see above.

    try:
        from routers.event_team import INVITE_SYNC_KEYS, schedule_refresh
        if lead_row["is_booking"] and INVITE_SYNC_KEYS & set((body.fields or {}).keys()):
            schedule_refresh(lead_id)   # team calendar invites follow the change (2026-11-29)
    except Exception:
        logger.exception(f"Lead #{lead_id}: invite refresh hook failed")
    updated_lead = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    return await _full_detail(updated_lead)


@router.post("/admin/sales-leads/{lead_id}/activities")
async def add_activity(lead_id: int, body: ActivityIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    await _get_lead_row(lead_id)
    pb_row = await _get_playbook_row(lead_id)
    by = body.updated_by.strip() or "Someone"
    item = {"id": body.id or f"a{pb_row['id']}{int(datetime.utcnow().timestamp())}",
            "name": body.name.strip(), "price": body.price, "flat": bool(body.flat),
            "volunteer": None, "materials": None}
    await database.execute(
        # See the CAST(...) note above patch_sheet()'s requirements write —
        # same SQLAlchemy text()-vs-::cast bug, same fix.
        "UPDATE lead_sales_playbook SET activities = activities || CAST(:item AS JSONB), updated_by = :by, updated_at = NOW() WHERE lead_id = :id",
        values={"id": lead_id, "item": json.dumps([item]), "by": by},
    )
    await _log(pb_row["id"], by, "activity_added", detail=item["name"])
    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    return await _full_detail(lead_row)


@router.post("/admin/sales-leads/{lead_id}/activities/remove")
async def remove_activity(lead_id: int, body: ActivityRemoveIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    await _get_lead_row(lead_id)
    pb_row = await _get_playbook_row(lead_id)
    by = body.updated_by.strip() or "Someone"
    acts = pb_row["activities"]
    acts = json.loads(acts) if isinstance(acts, str) else (acts or [])
    kept = [a for a in acts if not (
        (body.id and a.get("id") == body.id) or (body.name and not body.id and a.get("name") == body.name)
    )]
    await database.execute(
        "UPDATE lead_sales_playbook SET activities = CAST(:acts AS JSONB), updated_by = :by, updated_at = NOW() WHERE lead_id = :id",
        values={"id": lead_id, "acts": json.dumps(kept), "by": by},
    )
    await _log(pb_row["id"], by, "activity_removed", detail=body.name or body.id)
    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    return await _full_detail(lead_row)


@router.post("/admin/sales-leads/{lead_id}/activities/field")
async def set_activity_field(lead_id: int, body: ActivityFieldIn, x_admin_password: Optional[str] = Header(None)):
    """Ops filling in a volunteer/materials against an already-chosen activity."""
    _require_admin(x_admin_password)
    await _get_lead_row(lead_id)
    pb_row = await _get_playbook_row(lead_id)
    by = body.updated_by.strip() or "Someone"
    acts = pb_row["activities"]
    acts = json.loads(acts) if isinstance(acts, str) else (acts or [])
    found = False
    for a in acts:
        if a.get("id") == body.id:
            if body.volunteer is not None:
                a["volunteer"] = body.volunteer
            if body.materials is not None:
                a["materials"] = body.materials
            found = True
            break
    if not found:
        raise HTTPException(status_code=404, detail="That activity isn't on this lead.")
    await database.execute(
        "UPDATE lead_sales_playbook SET activities = CAST(:acts AS JSONB), updated_by = :by, updated_at = NOW() WHERE lead_id = :id",
        values={"id": lead_id, "acts": json.dumps(acts), "by": by},
    )
    await _log(pb_row["id"], by, "updated", detail=f"activity assignment: {body.id}")
    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    return await _full_detail(lead_row)


@router.post("/admin/sales-leads/{lead_id}/new-activity")
async def suggest_new_activity(lead_id: int, body: NewActivityIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    await _get_lead_row(lead_id)
    pb_row = await _get_playbook_row(lead_id)
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Enter what the activity is before submitting it.")
    by = body.added_by.strip() or "Someone"
    entry = {"text": text, "added_by": by, "added_on": datetime.utcnow().isoformat()}
    await database.execute(
        "UPDATE lead_sales_playbook SET new_activity_suggestions = new_activity_suggestions || CAST(:entry AS JSONB), "
        "updated_by = :by, updated_at = NOW() WHERE lead_id = :id",
        values={"id": lead_id, "entry": json.dumps([entry]), "by": by},
    )
    await _log(pb_row["id"], by, "new_activity_suggested", detail=text)
    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    return await _full_detail(lead_row)


# ─── workflow: confirm booking -> send to ops -> ops ready ─────────────────

@router.post("/admin/sales-leads/{lead_id}/confirm-booking")
async def confirm_booking(lead_id: int, body: ConfirmBookingIn, x_admin_password: Optional[str] = Header(None)):
    """Sales' final step: lock in the Grand Total / balance received, flip
    the lead to a confirmed booking (same is_booking conversion admin.html's
    "Converted" status runs), and hand it to ops."""
    _require_admin(x_admin_password)
    await _get_lead_row(lead_id)
    pb_row = await _get_playbook_row(lead_id)
    by = body.updated_by.strip() or "Someone"

    try:
        await _do_convert_lead(lead_id, by)
    except HTTPException as e:
        if e.status_code != 400:
            raise
        # already a confirmed booking — fine, this can be called again to
        # correct the billing fields without re-converting.

    lead_sets, lead_values = [], {"id": lead_id}
    if body.grand_total is not None:
        lead_sets.append("client_budget = :gt")
        lead_values["gt"] = body.grand_total
        lead_sets.append("client_budget_manual = :cbm2")
        lead_values["cbm2"] = True
    if body.advance_received is not None:
        lead_sets.append("order_advance = :adv")
        lead_values["adv"] = body.advance_received
    if body.payment_method:
        lead_sets.append("payment_method = :pm")
        lead_values["pm"] = body.payment_method
    if lead_sets:
        await database.execute(f"UPDATE leads SET {', '.join(lead_sets)} WHERE lead_id = :id", values=lead_values)

    # Return gifts are billed separately (2026-10-02): open the Return Gift
    # Order for ops (pending stock check) BEFORE the discount sync below, so
    # the booking's Grand Total is computed without the gifts. Best-effort —
    # a missing migration 039 must not block confirming the booking.
    try:
        reqs_now = pb_row["requirements"]
        reqs_now = json.loads(reqs_now) if isinstance(reqs_now, str) else (reqs_now or {})
        gift_total = _gift_bill_total(reqs_now)
        if gift_total > 0:
            await database.execute(
                "UPDATE leads SET gift_order_total = COALESCE(gift_order_total, :t), "
                "gift_order_status = COALESCE(gift_order_status, 'pending_stock'), "
                "gift_order_updated_by = COALESCE(gift_order_updated_by, :by), "
                "gift_order_updated_at = COALESCE(gift_order_updated_at, NOW()) WHERE lead_id = :id",
                values={"t": gift_total, "by": by, "id": lead_id},
            )
    except Exception:
        logger.exception(f"Lead #{lead_id}: couldn't open the return gift order (run migration 039?)")

    # 2026-10-01, per Shruti — the booking's Grand Total must be the total
    # agreed with the client, with the difference from catalogue prices
    # shown as the discount (see _sync_discount_to_agreed_total). Re-run on
    # every confirm, so correcting the agreed figure here re-syncs it.
    # A failure here must not undo the confirmation itself.
    if body.grand_total is not None:
        try:
            await _sync_discount_to_agreed_total(lead_id, by, x_admin_password)
        except Exception:
            logger.exception(f"Lead #{lead_id}: couldn't sync booking discount to the agreed total")

    # only move the stage forward — calling this again to fix a number
    # shouldn't undo ops having already started.
    if pb_row["playbook_stage"] == "sales_intake":
        await database.execute(
            "UPDATE lead_sales_playbook SET playbook_stage = 'sent_to_ops', sent_to_ops_by = :by, sent_to_ops_at = NOW(), "
            "updated_by = :by, updated_at = NOW() WHERE lead_id = :id",
            values={"id": lead_id, "by": by},
        )
        await _log(pb_row["id"], by, "sent_to_ops")
    else:
        await database.execute(
            "UPDATE lead_sales_playbook SET updated_by = :by, updated_at = NOW() WHERE lead_id = :id",
            values={"id": lead_id, "by": by},
        )
        await _log(pb_row["id"], by, "updated", detail="billing details updated")

    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    return await _full_detail(lead_row)


@router.post("/admin/sales-leads/{lead_id}/ops-ready")
async def mark_ops_ready(lead_id: int, body: OpsReadyIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    await _get_lead_row(lead_id)
    pb_row = await _get_playbook_row(lead_id)
    by = body.updated_by.strip() or "Someone"
    if pb_row["playbook_stage"] == "sales_intake":
        raise HTTPException(status_code=400, detail="This lead hasn't been sent to ops yet.")
    await database.execute(
        "UPDATE lead_sales_playbook SET playbook_stage = 'ops_ready', ops_ready_by = :by, ops_ready_at = NOW(), "
        "updated_by = :by, updated_at = NOW() WHERE lead_id = :id",
        values={"id": lead_id, "by": by},
    )
    await _log(pb_row["id"], by, "ops_ready")
    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    return await _full_detail(lead_row)


# ─── customer quotation PDF (2026-10-03) ────────────────────────────────────
# Per Shruti: "generate a pdf quotation where the sales team person will
# select options like decor, activities, music, host, gifts etc. — these
# with pictures and pricing with a grand total estimate ... downloaded and
# then sent to the customer over whatsapp", with branding, logo and basic
# T&C (tentative pricing, valid 72 hours then re-review, not to be shared
# without permission). Sections follow the confirmation email's "Services
# Booked" order; a category with nothing picked prints "Not selected".
# Prices are the same lines and totals the page's Grand Total breakup shows
# (_list_breakdown): each service at its list price, then the discount down
# to the Sales Quote, which is the Estimated Total. Return gifts are billed
# separately, exactly as on the page.

QUOTE_VALID_HOURS = 72   # 2026-10-03, per Shruti — was 24


def _fmt_time_12h(t: Optional[str]) -> Optional[str]:
    if not t:
        return None
    try:
        hh, mm_ = str(t).strip()[:5].split(":")
        h = int(hh)
        return f"{(h % 12) or 12}:{int(mm_):02d} {'AM' if h < 12 else 'PM'}"
    except (ValueError, TypeError):
        return str(t)


def _ordinal_age(age: Optional[str]) -> Optional[str]:
    try:
        n = int(str(age).split(",")[0].strip())
    except (ValueError, TypeError):
        return None
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _show_link(name):
    from catalogue_data import show_page_link
    return show_page_link(name)


def _quotation_data(d: dict, issued_at_utc: datetime) -> tuple:
    """d = _full_detail() output. Returns (data for build_quotation_pdf,
    list of image paths to fetch)."""
    from catalogue_data import (
        DECOR_TIER_META, PHOTO_TIER_FEATURES, HOST_TIER_IMAGES, MUSIC_IMAGES, PHOTO_IMAGES,
        PINATA_NAME_TO_ID, resolve_pinata_image, resolve_activity_image,
        resolve_decor_image_by_name, resolve_gift_image_by_name, DECOR_ADDON_IMAGES,
        decor_image_is_reference, DECOR_REFERENCE_NOTE,
    )
    from quotation_builder import inr, SECTION_ICONS, MASCOT_PATH

    reqs = d.get("requirements") or {}
    acts = d.get("activities") or []
    kids = d.get("kids_count")
    B = _list_breakdown(reqs, acts, kids)
    by_key: Dict[str, list] = {}
    for it in B["items"] + B["gift_items"]:
        by_key.setdefault(it["key"], []).append(it)

    def first(key):
        lst = by_key.get(key) or []
        return lst[0] if lst else None

    def r(key):
        v = reqs.get(key)
        return v if isinstance(v, dict) else {}

    def cust(key):
        c = (r(key).get("customization") or "").strip()
        return f"Notes: {c}" if c else None

    unpriced = {"any": False}

    def priced(it, name, details=None, image=None):
        """A line from a breakdown item. A service with no list price and
        no quote yet (e.g. Custom Piñata) prints "To be confirmed"."""
        ln = {"name": name, "details": [x for x in (details or []) if x], "image": image}
        if it is None or (it.get("no_mrp") and not it.get("quote")):
            ln["price"] = None
            ln["price_text"] = "To be confirmed"
            unpriced["any"] = True
        else:
            # 2026-10-05, per Shruti: the price the customer is quoted, with
            # the list price struck through above it when it's lower.
            ln["price"] = it["quote"]
            if not it.get("no_mrp") and it["quote"] < it["mrp"] - 0.5:
                ln["strike"] = it["mrp"]
        return ln

    sections = []

    def add(label, lines, **kw):
        sections.append({"label": label, "lines": lines, "not_selected": not lines, **kw})

    # 1. Decor
    lines = []
    it = first("decor")
    if it:
        tier = r("decor").get("selected")
        theme = (r("decor").get("theme_name") or "").strip()
        if tier in DECOR_TIER_META:
            name = f"{theme} — {tier} Decor" if theme else f"{tier} Decor"
            from catalogue_data import THEMES as _TH
            _own = next(((((t.get("tierOverrides") or {}).get(tier) or {}).get("spec")) for t in _TH if t["n"] == theme), None)
            # A design with its own inclusions (Sustainable LED Decor, 2026-10-08).
            incl = [f"{l}: {v}" for l, v, na in (_own or DECOR_TIER_META[tier]["spec"]) if not na and v != "__THEME__"]
        else:
            name = f"{theme} — Custom Decor" if theme else "Custom Decor"
            incl = []
        det = []
        if incl:
            det.append(" · ".join(incl[:3]))
            if len(incl) > 3:
                det.append(" · ".join(incl[3:]))
        det.append(cust("decor"))
        img = resolve_decor_image_by_name(theme or None, tier)
        if img and decor_image_is_reference(theme or None, tier):
            det.append(DECOR_REFERENCE_NOTE)
        lines.append(priced(it, name, det, img))
    _dc_photo = {str(a.get("name") or "").strip(): "aref:" + str(a["photo_token"])
                 for a in (r("decor").get("addons") or []) if isinstance(a, dict) and a.get("photo_token")}
    for it in by_key.get("decor_addon") or []:   # Cake Table / Age Light / Cutouts (2026-10-24)
        # custom decor item photo (2026-11-21, per Shruti)
        lines.append(priced(it, f"Add-on: {it['label']}", None, _dc_photo.get(str(it.get("label") or "").strip())
                            or DECOR_ADDON_IMAGES.get(str(it.get("label") or "").strip())))
    # Decor options to choose from (2026-10-08, per Shruti) — each with its
    # photo, price and inclusions; NOT in the Estimated Total (only the decor
    # picked above is). Link to decor-options.html for bigger photos.
    from catalogue_data import decor_option, DECOR_OPTIONS_PAGE
    opt_ids = [x for x in (r("decor_options").get("ids") or []) if isinstance(x, str)]
    opt_quotes = r("decor_options").get("quotes") or {}
    # Website-uploaded designs ("ref-<n>", 2026-11-19 — #1312's "Sports —
    # Classic · Design 12" was dropped) come from decor_refs' cached list.
    from routers.decor_refs import _REF_OPTS as _refs
    _ref_by = {o["id"]: dict(o, included=[], needed=[]) for o in (_refs or [])}
    opts = [o for o in ((decor_option(x) or _ref_by.get(x)) for x in dict.fromkeys(opt_ids)) if o]
    # Only one decor option picked (2026-12-04, per Shruti): the decor line
    # shows that design's photo, not the default tier picture.
    if len(opts) == 1 and it and opts[0].get("image") and lines:
        lines[0]["image"] = opts[0]["image"]
        lines[0]["details"] = [d for d in (lines[0].get("details") or []) if d != DECOR_REFERENCE_NOTE]
    if opts:   # link first, so it sits with the options even across a page break
        def _tok(o):   # "uni-signature:22000" carries the sales quote to the page
            q = opt_quotes.get(o["id"])
            try:
                q = int(round(float(q))) if q not in (None, "") else None
            except (TypeError, ValueError):
                q = None
            return f"{o['id']}:{q}" if q is not None and q != int(o["price"]) else o["id"]
        url = DECOR_OPTIONS_PAGE + "?o=" + ",".join(_tok(o) for o in opts)
        lines.append({"name": f"{len(opts)} decor option{'s' if len(opts) > 1 else ''} for you to choose from",
                      "details": ["Tap the link for bigger photos, with everything included and not included in each design."],
                      "image": None, "price": None,
                      "link": {"url": url, "text": "View your decor options ↗"}})
    for i, o in enumerate(opts, 1):
        inc = o["included"]
        det = [" · ".join(inc[:3])] + ([" · ".join(inc[3:])] if len(inc) > 3 else [])
        det += [f"Needed from you: {x}" for x in o.get("needed") or []]
        try:   # the sales quote for this option (2026-10-08); list price if none
            q = float(opt_quotes.get(o["id"])) if opt_quotes.get(o["id"]) not in (None, "") else None
        except (TypeError, ValueError):
            q = None
        ln = {"name": f"Option {i}: {o['name']}", "details": det, "image": o["image"],
              "price": q if q is not None else o["price"],
              "price_text": "Not in the total" if it else "Option — pick one"}
        if q is not None and q < o["price"] - 0.5:
            ln["strike"] = o["price"]
        lines.append(ln)
    add("Decor", lines)

    # 2. Activities
    lines = []
    # Price-on-request activities (catalogue price 0) — True by id and name.
    cat_por = {}
    for x in _build_catalogue()["activities"]:
        if not x.get("price"):
            cat_por[x["id"]] = cat_por[x["name"]] = True
    for it in by_key.get("activity") or []:
        a = it.get("activity") or {}
        img = resolve_activity_image(a.get("id"), a.get("name"))
        if a.get("photo_token"):   # custom activity's own reference photo (2026-10-08)
            img = "aref:" + str(a["photo_token"])
        venue_note = activity_venue_note(a.get("id"), a.get("name"))
        if it["flat"] and not it["unit"]:
            lines.append({"name": a.get("name"), "details": [venue_note], "image": img,
                          "price": None, "price_text": "Price on request"})
            unpriced["any"] = True
            continue
        if it["flat"] and not (cat_por.get(a.get("id")) or cat_por.get(a.get("name"))):
            det = ["Flat price for the group"]
        elif it["flat"]:
            det = ["Price quoted for your party"]
        else:
            # Per-child: show the QUOTED rate (2026-10-05) — e.g. 70 kids ×
            # ₹900 per child, with the list total struck through.
            q_unit = (it["quote"] / it["qty"]) if it["qty"] else it["unit"]
            # List rate struck out before the quoted rate when it's lower
            # ("~~…~~" -> strike in quotation_builder), 2026-10-05.
            rate = (f"~~{inr(it['unit'])}~~ {inr(q_unit)}" if q_unit < it["unit"] - 0.005 else inr(q_unit))
            if kids or a.get("qty") not in (None, ""):
                det = [f"{it['qty']} kids × {rate} per child"]
            else:
                det = [f"{rate} per child — total shown for 1 child until the number of kids is confirmed"]
        ln = {"name": a.get("name"), "details": det + [venue_note], "image": img, "price": it["quote"]}
        if it["quote"] < it["mrp"] - 0.5:
            ln["strike"] = it["mrp"]
        _sl = _show_link(a.get("name"))   # show page link (2026-11-30)
        if _sl:
            ln["link"] = _sl
        lines.append(ln)
    act_notes = (r("activity_notes").get("customization") or "").strip()
    if act_notes:   # 2026-10-07 — the rep's remarks about the activities
        lines.append({"name": "Activity notes", "details": act_notes.splitlines(), "image": None, "price": None})
    add("Activities", lines)

    # 3. Host (+ host gifts add-on)
    lines = []
    it = first("host")
    if it and it.get("included_with"):
        # Spy activity -> Signature host at no extra cost (2026-10-05).
        tier = it.get("tier")
        lines.append({"name": f"{tier} Host", "image": HOST_TIER_IMAGES.get(tier) or HOST_TIER_IMAGES.get("Signature"),
                      "details": [f"Included with {it['included_with']} — no extra cost", cust("host")],
                      "price": None, "price_text": "Included"})
    elif it:
        tier = it.get("tier")
        lines.append(priced(it, f"{tier} Host" if tier else "Host (customised)", [cust("host")],
                            HOST_TIER_IMAGES.get(tier) or HOST_TIER_IMAGES.get("Signature")))
    hg = r("host_gifts")
    it = first("host_gifts")
    if it or (hg.get("selected") or "").strip():
        lines.append(priced(it, "Add-on: Host gifts", [hg.get("selected")]))
    from catalogue_data import host_profile_lines
    lines += host_profile_lines(r("host").get("profiles") or [])   # host profile links (2026-11-30)
    add("Host", lines)

    # 4. Music (+ add-ons)
    lines = []
    it = first("music")
    if it:
        sel_name = r("music").get("selected") or "Music"
        from catalogue_data import music_inclusions
        _mi = music_inclusions(sel_name)   # inclusions (2026-11-30)
        lines.append(priced(it, sel_name, [("Includes: " + _mi) if _mi else None, cust("music")], MUSIC_IMAGES.get(sel_name)))
    for it in by_key.get("music_addon") or []:
        lines.append(priced(it, f"Add-on: {it['label']}"))
    add("Music", lines)

    # 5. Pinata (+ bags / fillings)
    lines = []
    it = first("pinata_type")
    if it:
        sel_name = r("pinata_type").get("selected") or "Pinata"
        if sel_name == "Custom":
            sel_name = "Custom Pinata"
        lines.append(priced(it, sel_name, [cust("pinata_type")],
                            resolve_pinata_image(PINATA_NAME_TO_ID.get(r("pinata_type").get("selected")))))
    it = first("pinata_bags")
    if it:
        ln = priced(it, "Add-on: Pinata bags", ["One bag per child"])
        n_bags = kids or 1
        if ln.get("strike"):
            ln["details"] = [f"One bag per child · {n_bags} × ~~{inr(it['mrp'] / n_bags)}~~ {inr(it['quote'] / n_bags)}"]
        lines.append(ln)
    if r("pinata_fillings").get("selected") == "Yes":
        lines.append({"name": "Add-on: Pinata fillings", "details": ["Price confirmed once the pinata is built"],
                      "image": None, "price": None, "price_text": "To be confirmed"})
        unpriced["any"] = True
    add("Pinata", lines)

    # 6. Cake (sales-module only — not a website category)
    lines = []
    ck = r("cake")
    it = first("cake")
    if it or (ck.get("selected") or "").strip():
        lines.append(priced(it, "Cake", [ck.get("selected"), cust("cake")], "img/checklist-cake.jpg"))
    add("Cake", lines)

    # 7. Photographer
    lines = []
    it = first("photographer")
    if it:
        sel_name = r("photographer").get("selected") or "Photographer"
        tier_word = sel_name.replace(" Package", "")
        feats = PHOTO_TIER_FEATURES.get(tier_word) or []
        lines.append(priced(it, sel_name, [" · ".join(feats), cust("photographer")], PHOTO_IMAGES.get(sel_name)))
    add("Photographer", lines)

    # 8. E-Invite (+ Save the Date)
    lines = []
    it = first("einvite_type")
    if it:
        sel_name = r("einvite_type").get("selected")
        lines.append(priced(it, f"{sel_name} E-Invite" if sel_name else "E-Invite",
                            ["Personalised design, shared by our team once your party details are confirmed"]))
    it = first("save_the_date")
    if it:
        lines.append(priced(it, "Add-on: Save the Date"))
    add("E-Invite", lines)

    # 9. Return Gifts (+ packaging / thank-you tags) — billed separately
    lines = []
    rg = r("return_gifts")
    gifts = [g for g in (rg.get("selected_gifts") or []) if g and g.get("name")]
    cat_gifts = {g["name"]: g["price"] for g in _build_catalogue()["return_gifts_catalogue"]}
    if gifts:
        for g in gifts:
            try:
                qty = int(float(g.get("quantity") or 0))
            except (TypeError, ValueError):
                qty = 0
            unit = cat_gifts.get(g["name"])
            if unit is None:
                try:
                    unit = float(g.get("price") or 0)
                except (TypeError, ValueError):
                    unit = 0
            # Discounted price per gift (2026-10-21, per Shruti): MRP struck.
            try:
                d_unit = float(g.get("price")) if g.get("price") not in (None, "") else unit
            except (TypeError, ValueError):
                d_unit = unit
            if not unit:   # price on request (e.g. Live T-shirt Printing, 2026-11-13): the sales price, if any
                lines.append({"name": g["name"], "details": [f"{qty} × {inr(d_unit)}"] if (qty and d_unit) else ([f"{qty} pieces"] if qty else []),
                              "image": resolve_gift_image_by_name(g["name"]), "price": (d_unit * qty) if d_unit else None,
                              **({} if d_unit else {"price_text": "Price on request"})})
                continue
            if qty and d_unit < unit - 0.005:
                lines.append({"name": g["name"], "details": [f"{qty} × ~~{inr(unit)}~~ {inr(d_unit)}"],
                              "image": resolve_gift_image_by_name(g["name"]), "price": d_unit * qty, "strike": unit * qty})
                continue
            lines.append({"name": g["name"], "details": [f"{qty} × {inr(unit)}"] if qty else ["Quantity to be confirmed"],
                          "image": resolve_gift_image_by_name(g["name"]), "price": unit * qty})
        # A lower Sales Quote for the gifts (2026-10-05): one gift -> the
        # per-gift rate struck out like activities; several -> the list
        # prices stay struck and one "special price" line gives the total.
        it = first("return_gifts")
        g_mrp = sum(l["price"] or 0 for l in lines)   # already at the per-gift discounted prices
        if it and it.get("quote") is not None and it["quote"] < g_mrp - 0.5:
            for l in lines:
                l["strike"] = l["price"]
            if len(lines) == 1 and qty:
                q_unit = it["quote"] / qty
                lines[0]["details"] = [f"{qty} × ~~{inr(unit)}~~ {inr(q_unit)}"]
                lines[0]["price"] = it["quote"]
            else:
                for l in lines:
                    l["price"] = None
                    l["price_text"] = None
                lines.append({"name": "Special price for the return gifts above", "details": [],
                              "image": None, "price": it["quote"], "strike": g_mrp})
        if cust("return_gifts"):
            lines[-1]["details"].append(cust("return_gifts"))
    else:
        it = first("return_gifts")
        if it:
            det = []
            if rg.get("type"):
                det.append(rg["type"])
            if rg.get("budget"):
                det.append(f"Budget {inr(rg['budget'])} per child")
            det.append(cust("return_gifts"))
            lines.append(priced(it, "Return gifts", det))
    it = first("packaging")
    if it:
        lines.append(priced(it, f"Add-on: {r('packaging').get('selected')}"))
    it = first("return_gift_tags")
    if it:
        lines.append(priced(it, "Add-on: Personalised thank-you tags"))
    add("Return Gifts", lines, billed_separately=True)

    # Anything else priced on the sheet (keys the page lists generically).
    shown = {"decor", "decor_addon", "activity", "host", "host_gifts", "music", "music_addon", "pinata_type", "pinata_bags",
             "cake", "photographer", "einvite_type", "save_the_date", "return_gifts", "packaging", "return_gift_tags"}
    others = [priced(it, it["label"]) for it in B["items"] if it["key"] not in shown]
    if others:
        add("Other", others)

    # ── totals: same figures as the page's Grand Total bar ───────────────
    # 2026-10-09, per Shruti — a line quoted ABOVE its website/list price
    # (travel, hidden costs…) is shown at the quoted price only: it counts
    # at its quote in the list-price total too, so no MRP and no "extra
    # charges" row ever reaches the client.
    subtotal = round(sum(max(float(i["mrp"]), float(i["quote"])) for i in B["items"]), 2)
    estimate = B["quote_total"]
    if d.get("client_budget_manual") and d.get("client_budget") is not None and float(d["client_budget"]) < estimate:
        estimate = float(d["client_budget"])
    discount = round(subtotal - float(estimate), 2)
    # Split (2026-10-05): what the line quotes already take off the list
    # prices, and any further discount typed into the Sales Quote box.
    discount_items = round(subtotal - B["quote_total"], 2)
    discount_extra = round(B["quote_total"] - float(estimate), 2)

    # ── header / details ─────────────────────────────────────────────────
    ist = issued_at_utc + IST_OFFSET
    valid = ist + timedelta(hours=QUOTE_VALID_HOURS)
    fmt = lambda t: t.strftime("%d %b %Y, %I:%M %p").lstrip("0").replace(", 0", ", ") + " IST"
    child = (d.get("child_name") or "").split(",")[0].strip()
    age_ord = _ordinal_age(d.get("child_age"))
    if child:
        party_title = f"{child}'s {age_ord} Birthday Party" if age_ord else f"{child}'s Birthday Party"
    else:
        party_title = "Your Birthday Party"
    event_date = None
    if d.get("event_date"):
        try:
            ed = date.fromisoformat(d["event_date"][:10])
            event_date = ed.strftime("%a, %d %b %Y").replace(" 0", " ")
        except ValueError:
            event_date = d["event_date"]
    times = " – ".join(filter(None, [_fmt_time_12h(d.get("event_start_time")), _fmt_time_12h(d.get("event_end_time"))]))
    vt = next((v["label"] for v in VENUE_TYPES if v["value"] == d.get("venue_type")), d.get("venue_type"))
    if vt in ("Not Decided Yet",):
        vt = None
    venue = d.get("venue") or None
    venue_text = f"{venue} ({vt})" if venue and vt else (venue or vt)
    details = [
        ("Prepared for", d.get("client_name") if d.get("client_name") != "New Sales Lead" else None),
        ("Mobile", d.get("mobile")),
        ("Birthday child", ", ".join(filter(None, [d.get("child_name"), f"turning {d['child_age']}" if d.get("child_age") else None]))),
        ("Event date", event_date),
        ("Time", times or None),
        # 2026-10-05, per Shruti — venue handover & packup times.
        # Always shown — we need these from the client (2026-10-05).
        ("Venue handover", _fmt_time_12h(d.get("venue_handover_time")) or "To be confirmed"),
        ("Packup", _fmt_time_12h(d.get("packup_time")) or "To be confirmed"),
        ("No. of kids", str(kids) if kids else None),
        ("Venue", venue_text),
        ("Theme", d.get("theme")),
    ]
    # Event schedule from the sales panel (2026-10-05, per Shruti).
    schedule = []
    for it in d.get("event_schedule") or []:
        t, i = (it.get("time") or "").strip(), (it.get("item") or "").strip()
        if t or i:
            schedule.append((_fmt_time_12h(t) if re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", t) else t, i))
    data = {
        "schedule": schedule,
        "quote_no": f"WSQ-{d['lead_id']}-{ist.strftime('%d%m%y-%H%M')}",
        "issued_at_text": fmt(ist),
        "valid_until_text": fmt(valid),
        "valid_hours": QUOTE_VALID_HOURS,
        "prepared_by": d.get("sales_lead_name"),
        "party_title": party_title,
        "client_name": d.get("client_name"),
        "client_first_name": greeting_name(d.get("client_name")) if d.get("client_name") != "New Sales Lead" else "",
        "child_first_name": child,
        "details": details,
        "sections": sections,
        "totals": {
            "subtotal": subtotal, "discount": discount, "estimate": float(estimate),
            "discount_items": discount_items, "discount_extra": discount_extra,
            "gift_total": B["gift_total"], "gift_mrp": B["gift_mrp"], "has_unpriced": unpriced["any"],
        },
        "extra_terms": d.get("terms_conditions"),
    }
    # Digital party page link (2026-11-30, per Shruti).
    try:
        from catalogue_data import party_page_url
        _oq = r("decor_options").get("quotes") or {}
        def _dt(i):
            try:
                v = _oq.get(i)
                return f"{i}:{int(round(float(v)))}" if v not in (None, "") else i
            except (TypeError, ValueError):
                return i
        data["party_page_url"] = party_page_url(
            [_dt(x) for x in (r("decor_options").get("ids") or []) if isinstance(x, str)],
            r("host").get("profiles") or [],
            [a.get("name") for a in (d.get("activities") or [])],
            [(g.get("name"), g.get("quantity"), g.get("price")) for g in (r("return_gifts").get("selected_gifts") or []) if isinstance(g, dict)],
            plan=d.get("party_token"))
    except Exception:
        logger.exception("party page link failed")
    paths = [MASCOT_PATH] + list(SECTION_ICONS.values())
    for s in sections:
        paths += [ln.get("image") for ln in s["lines"] if ln.get("image")]
    return data, paths


async def load_activity_photos(images: dict, paths) -> None:
    """Custom-activity reference photos ("aref:<token>" image keys) from
    activity_ref_images into the PDF's image map (2026-10-08)."""
    from routers.decor_refs import activity_photo_bytes
    from quotation_builder import _thumb
    for p in paths:
        if str(p).startswith("aref:") and p not in images:
            raw = await activity_photo_bytes(str(p)[5:])
            th = _thumb(raw) if raw else None
            if th:
                images[p] = th


@router.get("/admin/sales-leads/{lead_id}/quotation.pdf")
async def quotation_pdf(lead_id: int, by: Optional[str] = None, hide_total: bool = False,
                        x_admin_password: Optional[str] = Header(None)):
    """The customer quotation as a PDF download (see the section comment
    above). Uses what's SAVED on the lead — sales-leads.html saves any
    pending edits before calling this. Logged to the lead's edit history."""
    from quotation_builder import build_quotation_pdf, fetch_images, quotation_filename, inr
    _require_admin(x_admin_password)
    lead_row = await _get_lead_row(lead_id)
    pb_row = await _get_playbook_row(lead_id)
    d = await _full_detail(lead_row)
    try:
        from routers.decor_refs import website_ref_options
        await website_ref_options()   # uploaded decor designs for "Decor options"
    except Exception:
        pass
    data, paths = _quotation_data(d, datetime.utcnow())
    images = await fetch_images([p for p in paths if not str(p).startswith("aref:")])
    await load_activity_photos(images, paths)
    # Uploaded decor reference photo, if any (2026-10-06).
    from booking_quote import apply_decor_ref
    from routers.decor_refs import current_for_lead
    apply_decor_ref(data, images, await current_for_lead(lead_id, with_image=True))
    # "Hide total" (2026-10-07) — for showing several combinations of options.
    data["hide_total"] = bool(hide_total)
    pdf = build_quotation_pdf(data, images)
    actor = (by or "").strip() or "Someone"
    try:
        # Logged as "updated": lead_sales_playbook_log.action has a CHECK list
        # (migration 028) with no quotation action, so a new action name was
        # rejected and the history entry silently dropped (found 2026-10-05).
        await _log(pb_row["id"], actor, "updated",
                   detail=f"quotation generated: {data['quote_no']} · estimated total {inr(data['totals']['estimate'])}"
                          + (" (total hidden on the PDF)" if hide_total else ""))
    except Exception:
        logger.exception(f"Lead #{lead_id}: couldn't log quotation_generated")
    fname = quotation_filename(data)
    return Response(
        content=pdf, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"',
                 "X-Quote-Filename": fname, "Access-Control-Expose-Headers": "X-Quote-Filename",
                 "Cache-Control": "no-store"},
    )
