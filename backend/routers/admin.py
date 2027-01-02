"""
Internal admin booking-management page (admin.html — NOT accessible to the
end customer). Lets team members review every booking's captured details,
assign a person / value against each field, add remarks, remove a service,
add a coupon, and track payment status.

Two different editing models live side by side here, by design:

  1. "Customer & Event Details" section — DIRECT WRITE. Customer's Choice
     is read-only (frozen, showing exactly what the customer submitted).
     Updated Value is editable; saving it writes straight into the real
     `leads` column (blank + save clears the field to NULL). This is the
     one place this page is allowed to mutate the original booking record.
  2. Everything else (Services / Add-ons / Billing & Rewards) — OVERRIDE.
     Customer's Choice is editable but never touches `leads` or
     builder_snapshot — it's stored in booking_field_overrides, and always
     falls back to the value originally captured from the customer when no
     override exists. Assigned Value holds the vendor/person/admin note.

Every change (direct-write value, customer choice, assigned value,
remarks, removed/restored, new custom field) is appended to
booking_change_log with an IST timestamp and the name of whoever made it.

ROUND 1 SCOPE (2026-08-15, per Shruti): Grand Total and Balance Due are
read-only DISPLAYS — no Current Value/Save on either row, they're always
system-computed. Balance Due is Grand Total − Advance Paid, live off each
field's resolved value (2026-08-19). Grand Total itself is the actual
payable total (client_budget), live-recalculated when Discount % changes
but NOT re-derived from today's service selections otherwise — an admin
override like "Host: Premium → Signature" is an operational note, not a
new price agreement (2026-09-10 — see the recalculation block in
get_booking_detail() for the exact formula and its one known limitation).
Vendor assignment is free text for every service for now (a proper
vendor-master-table + dropdown is planned as a follow-up once Shruti
provides the vendor list). Customer's Choice for Decor/Host/Music/
Photography/Piñata/E-Invite is a dropdown constrained to the site's actual
catalogue options.

NOTE for Shruti: edits made here do NOT re-send emails and do NOT
recalculate real pricing/payment totals — this page is a team-facing
record-keeping + assignment tool on top of the booking, not a re-trigger of
the customer-facing flow. 2026-09-22 exception: saving Event Photos
Link(s) DOES push a row to the "Event Photos" tab of the Google Sheet (see
_push_event_photos_to_sheet below) — every other field still only writes
here.
"""
import asyncio
import hmac
import httpx
import json
import logging
import re
from datetime import datetime, timedelta, date as date_cls
from typing import Optional, List, Dict

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from database import database
from config import settings
from security import password_role
import catalogue_data as cat
from types import SimpleNamespace
from invoice_builder import assemble_invoice_data, build_invoice_pdf, invoice_filename
from booking_pricing import (
    gifts_billed_separately, to_be_confirmed, tbc_state,
    compute_billing, compute_adjustments, freebie_activity_names, parse_csv as _parse_csv_names,
    PACKAGING_KEY_TO_LABEL, PACKAGING_UNIT_PRICE, DJ_LIGHTS_PRICE, DJ_SMOKE_PRICE, DECOR_ADDONS,
    TAG_NOTE_UNIT_PRICE, TAG_NOTE_MIN_QTY, PINATA_BAG_PRICE, DECOR_PRICES, ACTIVITY_PRICES,
)
from routers.leads import (
    _services_detail_list, _party_title, _fmt_date_long, _gmail_send, _get_gmail_access_token,
    _get_or_create_invoice_number, _order_addon_rows_raw, _sheet_service_columns,
    _send_user_ack, LeadSubmitRequest,
)

router = APIRouter()
logger = logging.getLogger(__name__)

IST_OFFSET = timedelta(hours=5, minutes=30)


# ─── AUTH ─────────────────────────────────────────────────────────────────
# Single shared password (ADMIN_PASSWORD, set in Railway env vars), sent by
# the frontend on every request as the X-Admin-Password header.

def _require_admin(x_admin_password: Optional[str] = Header(None)):
    """Accepts the admin OR the sales password (constant-time compares, in
    security.password_role). Which endpoints the sales password may reach is
    decided once, centrally, by security.py's middleware (SALES_ALLOWED) —
    by the time a sales request gets here it has already been allowed."""
    if not settings.ADMIN_PASSWORD:
        raise HTTPException(status_code=503, detail="Admin page is not configured (ADMIN_PASSWORD not set).")
    role = password_role(x_admin_password)
    if role is None:
        raise HTTPException(status_code=401, detail="Incorrect password.")
    return role


@router.get("/whoami")
async def whoami(x_admin_password: Optional[str] = Header(None)):
    """Tells admin.html which login this is, so it can show only the tabs
    that login may use (2026-10-01, sales-team logins)."""
    return {"role": _require_admin(x_admin_password)}


# ─── IST FORMATTING ───────────────────────────────────────────────────────

_ORDINAL_SUFFIXES = {1: "st", 2: "nd", 3: "rd"}


def _ordinal(n: int) -> str:
    if 11 <= (n % 100) <= 13:
        return f"{n}th"
    return f"{n}{_ORDINAL_SUFFIXES.get(n % 10, 'th')}"


def _to_ist_str(dt) -> Optional[str]:
    """Converts a UTC (aware or naive) datetime — as stored in Postgres
    TIMESTAMPTZ columns — to an IST display string. IST is a fixed
    UTC+5:30 offset (no DST), so this is a straight add, not a timezone
    library conversion."""
    if dt is None:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except ValueError:
            return dt
    if dt.tzinfo is not None:
        dt = (dt - dt.utcoffset()).replace(tzinfo=None)  # normalize to naive UTC
    ist = dt + IST_OFFSET
    return f"{_ordinal(ist.day)} {ist.strftime('%b %Y, %I:%M %p')} IST"


def _to_ist_short_str(dt) -> Optional[str]:
    """2026-09-23, per Shruti -- the sales-to-admin sync's provenance prefix
    ("[Copied from Sales by X on ...]") was too long and read like a comment
    glued onto the value. Short form instead: "DD/MM/YYYY H:MMAM/PM", no
    leading zero on the hour, no space before AM/PM (e.g. "23/09/2026
    10:57PM"), used inside "[who, when]"."""
    if dt is None:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except ValueError:
            return dt
    if dt.tzinfo is not None:
        dt = (dt - dt.utcoffset()).replace(tzinfo=None)  # normalize to naive UTC
    ist = dt + IST_OFFSET
    hour12 = ist.strftime('%I').lstrip('0') or '12'
    return f"{ist.strftime('%d/%m/%Y')} {hour12}:{ist.strftime('%M%p')}"


def _date_str(d) -> Optional[str]:
    if d is None:
        return None
    if isinstance(d, str):
        return d
    return d.isoformat()


def _display_value(v) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, date_cls):
        return v.isoformat()
    return str(v)


# ─── FIELD CATALOG ────────────────────────────────────────────────────────
# One entry per predefined field. `admin_only` fields have no source value
# from the customer's submission — the admin fills them in directly.

FIELD_CATALOG = [
    # Customer & Event Details — captured in Step 0 + checkout. DIRECT WRITE:
    # Updated Value here writes straight into the matching `leads` column
    # (field key == column name for every field in this section).
    {"key": "parent_name",         "label": "Parent Name",           "section": "Customer & Event Details"},
    {"key": "phone",                "label": "Phone",                  "section": "Customer & Event Details"},
    {"key": "email",                "label": "Email",                  "section": "Customer & Event Details"},
    {"key": "child_names",          "label": "Child Name(s)",          "section": "Customer & Event Details"},
    {"key": "child_ages",           "label": "Child Age(s)",           "section": "Customer & Event Details"},
    {"key": "child_genders",        "label": "Child Gender(s)",        "section": "Customer & Event Details"},
    {"key": "child_dobs",           "label": "Child DOB(s)",           "section": "Customer & Event Details"},
    {"key": "kids_count",           "label": "Kids Count",             "section": "Customer & Event Details"},
    {"key": "event_date",           "label": "Event Date",             "section": "Customer & Event Details"},
    {"key": "event_time",           "label": "Event Time",             "section": "Customer & Event Details"},
    # 2026-10-05, per Shruti — the sales panel's Venue Handover / Packup
    # times, on the booking too. No leads column: stored as overrides (NOT
    # direct-write, see DIRECT_WRITE_FIELDS), original = the sales sheet's.
    {"key": "venue_handover_time",  "label": "Venue Handover Time",    "section": "Customer & Event Details"},
    {"key": "packup_time",          "label": "Packup Time",            "section": "Customer & Event Details"},
    # 2026-12-05, per Shruti — "is the packup time strict?" (restaurants);
    # 'Yes' or blank, highlighted on the ops sheet, decorator page and T-1 email.
    {"key": "packup_strict",        "label": "Packup Time is Strict",  "section": "Customer & Event Details"},
    {"key": "venue",                "label": "Venue",                  "section": "Customer & Event Details"},
    {"key": "venue_maps_link",      "label": "Venue Maps Link",        "section": "Customer & Event Details"},
    {"key": "venue_contact_name",   "label": "Venue Contact Name",     "section": "Customer & Event Details"},
    {"key": "venue_contact_phone",  "label": "Venue Contact Phone",    "section": "Customer & Event Details"},
    {"key": "location_type",        "label": "Location Type",          "section": "Customer & Event Details"},
    {"key": "theme",                "label": "Theme",                  "section": "Customer & Event Details"},
    # 2026-08-19, per Shruti: City moved below Pincode (City auto-fills from
    # Pincode — see PINCODE_CITY_MAP/onPincodeInput() in admin.html — so it
    # reads more naturally once Pincode has already been entered above it).
    {"key": "pincode",              "label": "Pincode",                "section": "Customer & Event Details"},
    {"key": "city",                 "label": "City",                   "section": "Customer & Event Details"},

    # Services — derived from builder_snapshot. Customer's Choice is a
    # dropdown for the fixed-option services; Assigned Value holds the
    # vendor/host/volunteer name (free text for now).
    {"key": "svc_decor",       "label": "Decor",             "section": "Services"},
    {"key": "svc_activities",  "label": "Activities",        "section": "Services"},
    # Client-facing remarks about the activities, from the sales panel
    # (2026-10-07) — on the party plan PDF and the summary email.
    {"key": "activities_notes", "label": "Activities: Remarks",  "section": "Services", "admin_only": True},
    {"key": "svc_host",        "label": "Host",               "section": "Services"},
    {"key": "svc_dj",          "label": "Music (DJ)",        "section": "Services"},
    {"key": "svc_pinata",      "label": "Piñata",            "section": "Services"},
    {"key": "svc_einvite",     "label": "E-Invite",          "section": "Services"},
    {"key": "einvite_save_the_date", "label": "E-Invite: Save the Date", "section": "Services", "admin_only": True},
    {"key": "einvite_pickup_time",   "label": "E-Invite: Pickup Time",   "section": "Services", "admin_only": True},
    {"key": "einvite_venue",         "label": "E-Invite: Venue on Invite", "section": "Services", "admin_only": True},
    {"key": "einvite_rsvp",          "label": "E-Invite: RSVP Contact",  "section": "Services", "admin_only": True},
    {"key": "einvite_instructions",  "label": "E-Invite: Instructions",  "section": "Services", "admin_only": True},
    {"key": "svc_photo",       "label": "Photography",       "section": "Services"},
    {"key": "svc_gifts",       "label": "Gifts",              "section": "Services"},
    # Cake (2026-10-07, per Shruti) — sales-module only (not on the website):
    # what was ordered + its price, carried over on Convert to Booking and
    # added to Total MRP (booking_pricing.compute_billing). Assigned = baker.
    {"key": "svc_cake",        "label": "Cake",               "section": "Services", "admin_only": True},
    {"key": "svc_cake_price",  "label": "Cake: Price (₹)",    "section": "Services", "admin_only": True},

    # Add-ons
    {"key": "addon_dj_lights",       "label": "Music Lights",           "section": "Add-ons"},
    {"key": "addon_dj_smoke",        "label": "Music Smoke Machine",    "section": "Add-ons"},
    # Decor add-ons (2026-10-24, per Shruti) — Rs 1,500 each.
    {"key": "addon_decor_cake_table", "label": "Decor: Cake Table",     "section": "Add-ons"},
    {"key": "addon_decor_age_light",  "label": "Decor: Age Light",      "section": "Add-ons"},
    {"key": "addon_decor_cutouts",    "label": "Decor: Cutouts",        "section": "Add-ons"},
    {"key": "addon_decor_welcome",    "label": "Decor: Welcome Arch + Welcome Board", "section": "Add-ons"},   # 2026-11-01, Rs 3,000
    {"key": "addon_decor_welcome_board", "label": "Decor: Welcome Board", "section": "Add-ons"},   # 2026-11-13, Rs 1,000
    {"key": "addon_decor_welcome_arch",  "label": "Decor: Welcome Arch",  "section": "Add-ons"},   # 2026-11-13, Rs 1,750
    {"key": "addon_decor_hp_platform",   "label": "Decor: Platform 9¾ Entrance", "section": "Add-ons"},   # 2026-12-12, Rs 2,500 (Harry Potter)
    {"key": "addon_decor_hp_table",      "label": "Decor: Harry Potter Table Setup", "section": "Add-ons"},   # 2026-12-12, Rs 5,000 up to 16 kids
    {"key": "addon_decor_custom",        "label": "Decor: Custom items",  "section": "Add-ons", "admin_only": True},
    {"key": "addon_tshirt_setup",        "label": "Live T-shirt printing: setup cost", "section": "Add-ons", "admin_only": True},   # 2026-11-20, ₹
    {"key": "host_profiles",             "label": "Host profile (client page)", "section": "Add-ons", "admin_only": True},   # 2026-11-30, comma ids from js/profiles.js
    {"key": "ops_tshirt_checklist",      "label": "Live T-shirt printing checklist", "section": "Add-ons", "admin_only": True},   # 2026-11-19, JSON {card,designs,names,count}
    {"key": "addon_decor_design",        "label": "Decor: Finalized design", "section": "Add-ons", "admin_only": True},   # 2026-11-15, "<option id>|<name>"   # 2026-11-13, JSON [{"name","price"}]
    # Tables & chairs on rent (2026-10-25, per Shruti) — quantities + cover from
    # the website / sales panel; Quote (₹) is what goes into Total MRP.
    {"key": "addon_rent_tables",      "label": "Tables & Chairs: Tables (2×4 ft)", "section": "Add-ons"},
    {"key": "addon_rent_table_cover", "label": "Tables & Chairs: Table Cover",     "section": "Add-ons"},
    {"key": "addon_rent_chairs",      "label": "Tables & Chairs: Chiavari Chairs", "section": "Add-ons"},
    {"key": "addon_rent_kids_chairs", "label": "Tables & Chairs: Kids' Crossback Chairs", "section": "Add-ons"},   # 2026-11-02
    {"key": "addon_rent_notes",       "label": "Tables & Chairs: Setup Notes",     "section": "Add-ons"},
    {"key": "addon_rent_price",       "label": "Tables & Chairs: Quote (₹)",       "section": "Add-ons", "admin_only": True},
    # Physical invites (2026-10-25) — designed on theme, printed, delivered home; quoted.
    {"key": "addon_phys_inv_qty",     "label": "Physical Invites: Quantity",       "section": "Add-ons"},
    {"key": "addon_phys_inv_notes",   "label": "Physical Invites: Notes",          "section": "Add-ons"},
    {"key": "addon_phys_inv_price",   "label": "Physical Invites: Quote (₹)",      "section": "Add-ons", "admin_only": True},
    {"key": "addon_gift_packaging",  "label": "Gift Packaging",         "section": "Add-ons"},
    {"key": "addon_gift_note",       "label": "Gift Thank-You Note",    "section": "Add-ons"},
    # Customer's own gifts packed by us (2026-10-25) — shown inline on the Gift Packaging row.
    {"key": "addon_gift_pack_qty",   "label": "Gift Packaging: No. of gifts (customer's own)", "section": "Add-ons"},
    # 2027-01-02, per Shruti: price per pack typed on the Gift Packaging row
    {"key": "addon_gift_pack_price", "label": "Gift Packaging: Price per pack (₹)", "section": "Add-ons", "admin_only": True},
    {"key": "addon_pinata_bags",     "label": "Piñata Bags",            "section": "Add-ons", "admin_only": True},
    {"key": "addon_pinata_bags_qty", "label": "Piñata Bags: quantity",  "section": "Add-ons", "admin_only": True},   # 2026-12-03
    {"key": "addon_pinata_fillings", "label": "Piñata Fillings",        "section": "Add-ons", "admin_only": True},
    # Custom add-ons (2026-10-25, per Shruti): name + price, JSON list.
    {"key": "client_address",        "label": "Client Address (for invoice, optional)", "section": "Billing & Rewards", "admin_only": True},
    {"key": "addon_custom",          "label": "Custom Add-ons",         "section": "Add-ons", "admin_only": True},

    # Billing & Rewards — Grand Total / Balance Due are system-calculated
    # displays (read-only, see READ_ONLY_FIELDS below); everything else here
    # is admin-editable. Grand Total = client_budget (the real payable
    # total), live-recalculated only when Discount % changes — see
    # get_booking_detail()'s recalculation block (2026-09-10, per Shruti).
    # 2026-09-24, per Shruti — sum of every currently selected service/
    # add-on/activity/gift BEFORE Discount % is applied (system-calculated
    # display, same as Grand Total — see READ_ONLY_FIELDS below and
    # booking_pricing.compute_billing()).
    {"key": "bill_total_mrp",       "label": "Total MRP",              "section": "Billing & Rewards"},
    {"key": "bill_grand_total",     "label": "Grand Total",            "section": "Billing & Rewards"},
    # 2026-09-25, per Shruti — "give an option for a value discount or %
    # discount ... give user option to choose from either." bill_discount_type
    # picks which of bill_discount_pct / bill_discount_value the Grand
    # Total actually uses (see booking_pricing.compute_billing()); the one
    # not selected is just ignored, not cleared, so switching back and
    # forth doesn't lose either number.
    # 2026-10-12, per Shruti — line-wise sales quote on the booking (JSON
    # {line key: ₹}); shown as its own table, see booking_pricing.line_key().
    {"key": "bill_line_quotes",     "label": "Sales quote by item",    "section": "Billing & Rewards", "admin_only": True},
    {"key": "bill_discount_type",   "label": "Discount Type",          "section": "Billing & Rewards"},
    {"key": "bill_discount_pct",    "label": "Discount %",             "section": "Billing & Rewards"},
    {"key": "bill_discount_value",  "label": "Discount Amount (₹)",    "section": "Billing & Rewards", "admin_only": True},
    # 2026-10-09, per Shruti — sales quoted ABOVE the list prices (travel,
    # hidden costs): this gap is added to Grand Total but never shown to the
    # client as a separate charge (party plan / emails show the total only).
    {"key": "bill_quote_adjustment", "label": "Above list price (₹, internal)", "section": "Billing & Rewards", "admin_only": True},
    # 2026-08-24, per Shruti (Image 3c) — "the same [freebies/discounts]
    # should be visible on the admin page." System-calculated, same as
    # Grand Total (read-only, see READ_ONLY_FIELDS below) — bill_discount_pct
    # above is a % of the grand total and doesn't include freebie item
    # value, so these two carry the fuller picture (see order_total_savings/
    # order_freebies_text on LeadSubmitRequest in routers/leads.py).
    {"key": "bill_total_savings",   "label": "Total Savings (incl. Freebies)", "section": "Billing & Rewards"},
    {"key": "bill_freebies",        "label": "Freebies Unlocked",      "section": "Billing & Rewards"},
    {"key": "bill_advance",         "label": "Advance Paid",           "section": "Billing & Rewards"},
    {"key": "bill_balance",         "label": "Balance Due",            "section": "Billing & Rewards"},
    {"key": "bill_payment_method",  "label": "Payment Method",         "section": "Billing & Rewards"},
    {"key": "bill_payment_status",  "label": "Payment Status",         "section": "Billing & Rewards", "admin_only": True},
    # 2026-09-11, per Shruti — separate from Payment Status/Method above:
    # confirms the EVENT ITSELF settled (amount + mode), entered by the
    # event admin once delivered. The new monthly dashboard's "Realized"
    # revenue bucket depends on both of these being filled in, not just on
    # the event date having passed.
    {"key": "event_payment_confirmed_amount", "label": "Event Payment Confirmed (Rs.)", "section": "Billing & Rewards", "admin_only": True},
    {"key": "event_payment_confirmed_mode",   "label": "Event Payment Mode",            "section": "Billing & Rewards", "admin_only": True},
    # 2026-09-22, per Shruti — "every image has a google photos link
    # attached to it, add a field in admin to update this." Free text
    # (rendered as a textarea, see admin.html) since one event can have
    # several links; saving this ALSO pushes a row to the "Event Photos"
    # tab of the Google Sheet — see _push_event_photos_to_sheet below.
    {"key": "event_photos_link",    "label": "Event Photos Link(s)",   "section": "Event Schedule & Photos", "admin_only": True},
    # 2026-09-23, per Shruti — "add a new T&C field in admin as well to
    # capture sales lead T&C" / "add this section in admin" (Event
    # Schedule). Both textareas (see admin.html's event_photos_link-style
    # rendering), admin-only, filled in automatically at the moment a sales
    # lead converts to a booking (see _copy_sales_data_to_admin_overrides
    # below) and freely editable afterward like any other field here.
    {"key": "terms_conditions",     "label": "Terms & Conditions (Sales)", "section": "Billing & Rewards", "admin_only": True},
    {"key": "event_schedule_text",  "label": "Event Schedule",         "section": "Event Schedule & Photos", "admin_only": True},
    {"key": "bill_coupon_code",     "label": "Coupon Code",            "section": "Billing & Rewards"},
    # 2026-09-22, per Shruti — clarified this is specifically the
    # scratch-card reveal reward (reward_label/reward_type on the lead),
    # not some other kind of "reward", so the label makes that explicit.
    {"key": "bill_reward_won",      "label": "Scratch Card Reward Won", "section": "Billing & Rewards"},
    {"key": "bill_reward_redeemed", "label": "Scratch Card Reward Redeemed As", "section": "Billing & Rewards"},

    # Notes (2026-10-12, per Shruti — "please add this in the booking page as
    # well" / "move [post-event notes] from sales quote to bookings as this
    # will only be applicable for confirmed events"). Same keys as the sales
    # panel's columns (lead_sales_playbook): until edited here, a booking
    # shows whatever the sales panel holds (PLAYBOOK_NOTE_FIELDS below).
    # 2027-01-01, per Shruti: how the birthday child makes their entry —
    # songs, dance, anything the parents have planned. Sales can edit it;
    # shown on the ops sheet, the T-1 email and the host checklist.
    {"key": "child_entry",                "label": "Birthday Child Entry", "section": "Notes", "admin_only": True},
    {"key": "notes_special_instructions", "label": "Notes / Special Instructions", "section": "Notes", "admin_only": True},
    {"key": "notes_changes_updates",      "label": "Changes / Last-Minute Updates", "section": "Notes", "admin_only": True},
    {"key": "post_event_missing_items",   "label": "Missing / Damaged / Left-Behind Items", "section": "Notes", "admin_only": True},
    {"key": "post_event_client_feedback", "label": "Client Feedback", "section": "Notes", "admin_only": True},
    {"key": "post_event_internal_notes",  "label": "Internal Learning / What to Improve", "section": "Notes", "admin_only": True},
]

# "Event Schedule & Photos" split out of Billing & Rewards (2026-10-25, per Shruti).
SECTIONS = ["Customer & Event Details", "Services", "Add-ons", "Event Schedule & Photos", "Billing & Rewards", "Notes"]
PLAYBOOK_NOTE_FIELDS = ("notes_special_instructions", "notes_changes_updates",
                        "post_event_missing_items", "post_event_client_feedback", "post_event_internal_notes")
CATALOG_BY_KEY = {f["key"]: f for f in FIELD_CATALOG}

EVENT_TIMING_FIELDS = {"venue_handover_time", "packup_time"}
DIRECT_WRITE_FIELDS = {f["key"] for f in FIELD_CATALOG if f["section"] == "Customer & Event Details"} - EVENT_TIMING_FIELDS - {"packup_strict"}
# Payment Status values that mean the team HAS seen the advance arrive.
ADVANCE_CONFIRMED_STATUSES = ("Advance Paid Verified", "Complete")
READ_ONLY_FIELDS = {"bill_total_mrp", "bill_grand_total", "bill_balance", "bill_total_savings", "bill_freebies"}

# ─── Dropdown option lists ────────────────────────────────────────────────
# Each option is {"value": ..., "label": ...} — value is what's actually
# stored/compared against booking data, label is what the admin sees (so
# Decor can show "Theme - Tier - Rs. Price" without that price ever being
# saved as part of the value itself, which would break matching against
# older bookings if a price later changes).
# Host/Music/Photo/Piñata/E-Invite/coupon status lists are kept in sync by hand
# with builder.html (same convention catalogue_data.py itself uses).
# Decor is generated from catalogue_data.py's THEMES + DECOR_TIER_META
# directly, so it never drifts out of sync with the real theme/tier/price
# list — last synced 2026-08-15.

def _opt(value, label=None):
    return {"value": value, "label": label if label is not None else value}


_STD_DECOR_NAMES = {
    "Classic": "Classic Balloon Arch",
    "Premium": "Premium Decor",
    "Luxury": "Luxury Decor",
    "Signature": "Signature Decor",
}


def _build_decor_options():
    # "image" (2026-11-16, per Shruti — "decor dropdown in bookings - can you
    # add small images as well"): the design's photo, a site path the booking
    # page shows as a thumbnail in its decor picker.
    opts = []
    for theme in cat.THEMES:
        for tier, photo in theme["tierPhotos"].items():
            price = ((theme.get("tierOverrides") or {}).get(tier) or {}).get("price", cat.DECOR_TIER_META[tier]["price"])
            value = f'{theme["n"]} - {tier}'
            opts.append(dict(_opt(value, f'{value} - Rs. {price}'), image=f"img/{photo}" if photo else None))
    for tier, std_name in _STD_DECOR_NAMES.items():
        price = cat.DECOR_TIER_META[tier]["price"]
        std_photo = cat.STD_META.get(tier)
        opts.append(dict(_opt(std_name, f'{std_name} - Rs. {price}'), image=f"img/{std_photo}" if std_photo else None))
    opts.append(_opt("Custom Design"))
    return opts


# Tier/pinata labels now carry "Rs. Price" the same way Decor does (2026-08-18,
# per Shruti — "add pricing with the tier name"). Value stays the bare tier/
# pinata name (unpriced) so it still matches historical booking data and the
# DROPDOWN_VALUES membership check in _validate_choice_value below.
DECOR_OPTIONS = _build_decor_options()
_STD_DECOR_NAMES_REV = {v: k for k, v in _STD_DECOR_NAMES.items()}
_THEMES_BY_NAME = {t["n"]: t for t in cat.THEMES}


def _resolve_decor_override(value: Optional[str]) -> Optional[dict]:
    """Best-effort reconstruction of a builder_snapshot-shaped decor entry
    ({"n","id","p"}) from the admin override's plain display string -- see
    _build_decor_options above for exactly how that string is built.
    Used to fill the summary email's Decor section for bookings entered
    through the sales admin panel, which never populate builder_snapshot
    at all (2026-09-23, per Shruti — "decor is chosen in admin but is not
    showing up in the email"). id is left None (image/inclusions just get
    skipped, name + price still show) when the string doesn't match a
    known theme/tier or standard name -- e.g. a free-typed legacy value."""
    value = (value or "").strip()
    if not value:
        return None
    if value == "Custom Design":
        return {"n": value, "id": None, "p": None}
    if " - " in value:
        theme_name, tier = value.rsplit(" - ", 1)
        theme_match = _THEMES_BY_NAME.get(theme_name)
        if theme_match and tier in cat.DECOR_TIER_META:
            return {"n": value, "id": f"{theme_match['id']}-{tier.lower()}", "p": cat.DECOR_TIER_META[tier]["price"]}
    tier = _STD_DECOR_NAMES_REV.get(value)
    if tier:
        return {"n": value, "id": f"std-{tier.lower()}", "p": cat.DECOR_TIER_META[tier]["price"]}
    return {"n": value, "id": None, "p": None}
HOST_OPTIONS = [_opt(x, f'{x} - Rs. {cat.HOST_TIER_PRICES[x]}') for x in ["Premium", "Signature"]]
DJ_OPTIONS = [_opt(x, f'{x} - Rs. {cat.DJ_TIER_PRICES[x]}') for x in ["Classic", "Premium"]]
PHOTO_OPTIONS = [_opt(x, f'{x} - Rs. {cat.PHOTO_TIER_PRICES[x]}') for x in ["Classic", "Premium", "Signature"]]
PINATA_OPTIONS = [
    _opt(x, f'{x} - Rs. {cat.PINATA_TIER_PRICES[x]}') if x in cat.PINATA_TIER_PRICES else _opt(x)
    for x in ["Square Pinata", "Circle Pinata", "Number Pinata", "Readymade Pinata", "Custom Design"]
]
EINVITE_OPTIONS = [_opt(x) for x in [
    # "Custom Design" (2026-10-14, per Shruti — "most of the cases we make
    # custom invites"): ₹1,000 like the website; on the To be confirmed card.
    "No selection", "Custom Design", "Video Invite", "Art Party", "Frozen (Elsa)", "Frozen (Anna)", "Ramayana", "Little Singham",
    "Spy × K-Pop", "Spy Detective", "Spy Party (Classic)", "Spy Squad", "Unicorn",
    "Superhero (3D)", "Superhero (Pop Art)", "Football × Spy Mission", "Football × Spy Mission (Alt)",
    "Harry Potter", "Imposter Mission", "Imposter Mission (Alt)", "K-Pop Idol Collage", "K-Pop Bestie",
    "K-Pop Girl Group (Red)", "K-Pop Girl Group (Green)", "Lilo & Stitch", "Movie Night (Gold)",
    "Movie Night (Classic)", "Nani ka Ghar (Photoreal)", "Nani ka Ghar (Phone Call)",
]]
PAYMENT_METHOD_OPTIONS = [_opt(x) for x in ["Cash", "UPI Transfer", "Bank Transfer", "Internal Settle"]]
# "Partial Payment Pending" added 2026-09-22, per Shruti — the event-
# payment combined row (admin.html eventPaymentRowHtml/saveEventPaymentRow)
# offers this alongside "Complete" whenever the amount entered is less
# than Balance Due, so an admin recording a shortfall has an honest status
# to land on instead of being forced to either overstate it as Complete or
# leave Payment Status stale.
PAYMENT_STATUS_OPTIONS = [_opt(x) for x in ["Pending", "Advance Paid Pending Verification", "Advance Paid Verified", "Partial Payment Pending", "Complete"]]
# 2026-09-11, per Shruti — event-completion confirmation (distinct from
# Payment Status/Method above, which track advance-payment collection
# before the event). This is the event admin confirming how the event
# itself was settled.
EVENT_PAYMENT_MODE_OPTIONS = [_opt(x) for x in ["Cash", "GPay", "Internal Settle"]]
# 2026-09-25, per Shruti — "give an option for a value discount or %
# discount ... give user option to choose from either."
DISCOUNT_TYPE_OPTIONS = [_opt("%", "% (Percentage)"), _opt("value", "₹ (Flat Amount)")]

# ─── Lead → Booking status workflow (2026-08-19, per Shruti; reworked same
# day after her follow-up round — see migrations/017_lead_status_workflow.sql
# then 018_booking_flag_and_status_simplify.sql) ───────────────────────────
# admin.html now shows two separate tables — Leads and Bookings — split by
# the `is_booking` column (a lead becomes a booking either at direct
# checkout, or via the "Convert to Booking" action; never the reverse).
#
#   LEAD rows (is_booking=FALSE): status is one of LEAD_STATUSES, fully
#   editable via a dropdown, with a reason picker for Not Interested/DND
#   (item 5 — "no cancel button for leads, use status to update cancelled/
#   not interested"). No Cancel action here at all.
#
#   BOOKING rows (is_booking=TRUE): status is READ-ONLY, computed live by
#   _booking_display_status() as one of New/Upcoming/Complete/Cancelled —
#   never "Save Status" or "Convert" here (item 3), the only write action is
#   Cancel. Only 'Cancelled' is ever actually stored for a booking row (see
#   that function) — Upcoming/Complete are derived from event_date on every
#   read, so they can never go stale.
# "Did not Enquire" added 2026-10-07, per Shruti (migration 042).
# "Re-engage later" added 2026-10-16, per Shruti (migration 064).
# "Unanswered" added 2026-10-21, per Shruti (migration 073).
LEAD_STATUSES = ["New", "Unanswered", "Initial Discussions Done", "Proposal Sent", "Negotiations Ongoing", "Not Interested", "DND", "Did not Enquire", "Re-engage later",
                 "Followed up and did not respond"]   # 2026-12-13 (migration 100)
# "Converted" (2026-08-19, per Shruti follow-up: "add converted to the status
# dropdown for leads") is a DROPDOWN-ONLY value — it is never written to the
# `status` column (the leads_status_check constraint from migration 018
# deliberately excludes it; is_booking is the real conversion flag). Picking
# it and saving is special-cased in update_lead_status() to run the exact
# same conversion as the old dedicated Convert button (see _do_convert_lead())
# — hence LEAD_STATUSES (the real, storable set) stays separate from the
# dropdown's full option list.
LEAD_STATUS_DROPDOWN_VALUES = ["New", "Unanswered", "Re-engage later", "Initial Discussions Done", "Proposal Sent", "Negotiations Ongoing", "Converted", "Not Interested", "DND", "Did not Enquire"]
LEAD_STATUS_OPTIONS = [_opt(x) for x in LEAD_STATUS_DROPDOWN_VALUES]
BOOKING_DISPLAY_STATUSES = ["New", "Upcoming", "Payment Pending", "Feedback Pending", "Complete", "Cancelled"]

# Shown only when a lead is marked Not Interested / DND — i.e. it left the
# pipeline without converting.
NON_CONVERT_STATUSES = {"Not Interested", "DND"}
NON_CONVERT_REASONS = [
    "Seeking more discount", "Went ahead with a competitor", "Play area",
    "We did not pitch on time", "Venue monopoly",
    "Followed up and did not respond",   # 2026-12-22, per Shruti: a reason, not a status
    "Not celebrating",   # 2026-12-22, per Shruti
    "Others",
]
NON_CONVERT_REASON_OPTIONS = [_opt(x) for x in NON_CONVERT_REASONS]


def _booking_display_status(lead: dict, paid: bool = False, feedback: bool = True) -> str:
    if lead.get("status") == "Cancelled":
        return "Cancelled"
    event_date = lead.get("event_date")
    if not event_date:
        return "New"
    today = (datetime.utcnow() + timedelta(hours=5, minutes=30)).date()   # IST
    ed = event_date if isinstance(event_date, date_cls) else datetime.strptime(str(event_date), "%Y-%m-%d").date()
    # 2026-11-02, per Shruti: on the event day, recording the final payment
    # (or Payment Status = Complete) marks it Complete straight away.
    # 2026-11-16, per Shruti (#1299) — Complete only once the payment is
    # recorded; an event that has happened without it is "Payment Pending".
    if paid and ed <= today:
        # 2026-11-23, per Shruti — after payment, "Feedback Pending" until the
        # client's feedback form comes in.
        return "Complete" if feedback else "Feedback Pending"
    if ed < today:
        return "Payment Pending"
    return "Upcoming"


async def _feedback_lead_ids() -> set:
    """Bookings whose client feedback form has been submitted."""
    try:
        rows = await database.fetch_all("SELECT lead_id FROM party_feedback WHERE submitted_at IS NOT NULL")
    except Exception:
        return set()
    return {r["lead_id"] for r in rows}


async def _paid_lead_ids(ids=None) -> set:
    """Bookings whose event payment is recorded (Event Payment Confirmed, or
    Payment Status = Complete)."""
    rows = await database.fetch_all(
        """SELECT DISTINCT lead_id FROM booking_field_overrides
           WHERE NOT removed AND (
             (field_key = 'event_payment_confirmed_amount' AND COALESCE(TRIM(customer_choice_override), '') NOT IN ('', '0'))
             OR (field_key = 'bill_payment_status' AND LOWER(TRIM(COALESCE(customer_choice_override, ''))) = 'complete'))""")
    return {r["lead_id"] for r in rows}


# 2026-08-19, per Shruti follow-up: "if a booking is marked as cancelled, no
# further updates can be done on the values of the booking. same for leads
# that are marked as not converted." Locks the generic field-value editor
# (update_booking_field() below) only — status changes stay open for leads
# (Not Interested/DND -> anything else, including Converted) so a mis-click
# isn't a permanent dead end; a cancelled booking has no "un-cancel" path at
# all by design, so it's frozen for good once cancelled.
def _is_locked(is_booking: bool, status: Optional[str]) -> bool:
    if is_booking:
        return status == "Cancelled"
    return status in NON_CONVERT_STATUSES

# 2026-09-21, per Shruti (Image 7): the four Add-ons rows were plain text
# boxes — they are now dropdowns of the values the site itself offers. Prices
# shown are the same ones builder.html charges (mirrored in booking_pricing.py).
ADDON_LIGHTS_OPTIONS = [_opt("Yes", f"Yes - Rs. {DJ_LIGHTS_PRICE}"), _opt("No")]
ADDON_SMOKE_OPTIONS = [_opt("Yes", f"Yes - Rs. {DJ_SMOKE_PRICE}"), _opt("No")]
ADDON_NOTE_OPTIONS = [_opt("Yes", f"Yes - Rs. {TAG_NOTE_UNIT_PRICE}/gift (min. {TAG_NOTE_MIN_QTY})"), _opt("No")]
ADDON_PACKAGING_OPTIONS = [
    _opt("Paper Gift Bag", f"Paper Gift Bag - Rs. {PACKAGING_UNIT_PRICE['paper-bag']}/gift"),
    _opt("Gift Wrap", f"Gift Wrap - Rs. {PACKAGING_UNIT_PRICE['wrap']}/gift"),
    _opt("Gift Wrap + Paper Bag", f"Gift Wrap + Paper Bag - Rs. {PACKAGING_UNIT_PRICE['both']}/gift"),
    _opt("No packaging"),
]
# 2026-09-22, per Shruti — "this also should be a dropdown. don't add an
# MOQ. just give per bag pricing": same Yes/No + rate-in-the-label pattern
# as Lights/Smoke above, deliberately with no "(min. X)" clause like the
# Gift Note dropdown has, since there's no MOQ here.
ADDON_PINATA_BAGS_OPTIONS = [_opt("Yes", f"Yes - Rs. {PINATA_BAG_PRICE}/bag"), _opt("No")]

DROPDOWN_OPTIONS = {
    "addon_rent_table_cover": [_opt(c) for c in cat.RENTAL_COVERS],   # tables & chairs (2026-10-25)
    **{k: [_opt("Yes", f"Yes - Rs. {p}"), _opt("No")] for k, _n, p in DECOR_ADDONS},   # decor add-ons (2026-10-24)
    "addon_dj_lights": ADDON_LIGHTS_OPTIONS,
    "addon_dj_smoke": ADDON_SMOKE_OPTIONS,
    "addon_gift_packaging": ADDON_PACKAGING_OPTIONS,
    "addon_gift_note": ADDON_NOTE_OPTIONS,
    "addon_pinata_bags": ADDON_PINATA_BAGS_OPTIONS,
    "svc_decor": DECOR_OPTIONS,
    "svc_host": HOST_OPTIONS,
    "svc_dj": DJ_OPTIONS,
    "svc_photo": PHOTO_OPTIONS,
    "svc_pinata": PINATA_OPTIONS,
    "svc_einvite": EINVITE_OPTIONS,
    "bill_payment_method": PAYMENT_METHOD_OPTIONS,
    "bill_payment_status": PAYMENT_STATUS_OPTIONS,
    "bill_discount_type": DISCOUNT_TYPE_OPTIONS,
    "event_payment_confirmed_mode": EVENT_PAYMENT_MODE_OPTIONS,
}
# Plain value sets, for validation (label text is never compared).
DROPDOWN_VALUES = {key: {o["value"] for o in opts} for key, opts in DROPDOWN_OPTIONS.items()}

# Activities/Gifts are MULTI-select (a booking can have several) — Current
# Value stores a comma-joined list ("Canvas Painting, Tote Bag Painting" /
# "900ml Tumbler x2, Personalized Cap x1"), so they can't go through the
# single-value DROPDOWN_VALUES membership check above (a joined list will
# never equal one option value). Kept in a separate dict the frontend uses
# to build a multi-row picker (2026-08-18, per Shruti — "+ for multi-select").
ACTIVITY_OPTIONS = [
    {**_opt(n, (f'{n} - price on request' if not p else f'{n} - Rs. {p}' + ('' if flat else '/child'))), "price": p, "flat": flat}
    for _id, n, p, flat in cat.ACTIVITIES
]
GIFT_OPTIONS = [_opt(n, f'{n} - price on request' if not p else f'{n} - Rs. {p}') for _id, n, _img, p in cat.ACTIVE_GIFTS]
MULTI_OPTIONS = {
    "svc_activities": ACTIVITY_OPTIONS,
    "svc_gifts": GIFT_OPTIONS,
}
MULTI_WITH_QTY = {"svc_gifts"}   # gifts need a per-item quantity; activities don't

ASSIGNED_PLACEHOLDERS = {
    "svc_decor": "Decorator name",
    "svc_activities": "Vendor(s) / volunteer(s)",
    "svc_host": "Host name",
    "svc_dj": "Music vendor",
    "svc_pinata": "Vendor",
    "svc_photo": "Photographer / vendor",
    "svc_gifts": "Vendor",
    # 2026-09-10, per Shruti — Balance Due only ever reads Discount %/Advance
    # Paid's CURRENT VALUE (see the Balance Due auto-calc below); Assigned
    # Value has no effect on either field, so a real number typed in here
    # instead used to silently do nothing to the totals. There's no
    # "vendor" for a percentage or a payment amount either, so this
    # placeholder just makes the dead end explicit instead of inviting it.
    "bill_discount_pct": "Not used — edit Current Value",
    "bill_discount_type": "Not used — edit Current Value",
    "bill_discount_value": "Not used — edit Current Value",
    "bill_advance": "Not used — edit Current Value",
}


def _num_str(v) -> str:
    """Trims a whole-number float to look like an int ("8000" not
    "8000.0") in remarks/labels — same convention as the identical
    locally-scoped helper inside get_booking_detail()'s Grand Total block."""
    return str(int(v)) if v == int(v) else str(round(v, 2))


def _parse_snapshot(raw) -> dict:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {}


_CUSTOMER_PAYMENT_LABELS = {
    "online": "UPI / Bank Transfer",
    "branch": "Cash Deposit at Wondershop Experiences Head Office",
    "collect": "Cash Collection at Venue",
}


def _derive_original_value(key: str, lead: dict, snap: dict):
    """Returns the value originally captured from the customer for a given
    field key, or None if not applicable / not filled in."""

    if key in ("parent_name", "phone", "email", "child_names", "child_ages",
               "child_genders", "child_dobs", "kids_count", "event_time",
               "venue", "venue_maps_link", "venue_contact_name",
               "venue_contact_phone", "location_type", "theme", "city",
               "pincode", "payment_method"):
        v = lead.get(key)
        return str(v) if v is not None else None

    if key == "event_date":
        return _date_str(lead.get("event_date"))

    if key == "svc_decor":
        d = snap.get("decor")
        return d.get("n") if d else None
    if key == "svc_activities":
        acts = snap.get("activities") or []
        # Renamed activities (2026-10-08, cat.ACTIVITY_RENAMES) show under the new name.
        names = [cat.ACTIVITY_RENAMES.get(a.get("n"), a.get("n")) for a in acts if a.get("n")]
        return ", ".join(names) if names else None
    if key == "svc_host":
        h = snap.get("host")
        return h.get("tier") if h else None
    if key == "svc_dj":
        dj = snap.get("dj")
        return dj.get("tier") if dj else None
    if key == "svc_pinata":
        p = snap.get("pinata")
        return p.get("n") if p else None
    if key == "svc_einvite":
        e = snap.get("einvite")
        return e.get("n") if e and e.get("n") else "No selection"
    if key == "svc_photo":
        ph = snap.get("photo")
        return ph.get("tier") if ph else None
    if key == "svc_gifts":
        gifts = snap.get("gifts") or []
        parts = [f"{g.get('n')} x{g.get('qty')}" for g in gifts if g.get("n")]
        return ", ".join(parts) if parts else None

    if key in ("addon_rent_tables", "addon_rent_chairs", "addon_rent_kids_chairs", "addon_rent_table_cover", "addon_rent_notes"):
        rent = snap.get("rentals") or {}
        v = rent.get({"addon_rent_tables": "tables", "addon_rent_chairs": "chairs", "addon_rent_kids_chairs": "kids_chairs",
                      "addon_rent_table_cover": "cover", "addon_rent_notes": "note"}[key])
        return None if v in (None, "", 0) else str(v)
    if key == "addon_phys_inv_qty":
        q = (snap.get("physical_invites") or {}).get("qty")
        return str(q) if q else None
    if key in {k for k, _n, _p in DECOR_ADDONS}:
        name = next(n for k, n, _p in DECOR_ADDONS if k == key)
        picked = {str(x.get("n")) for x in (snap.get("decor_addons") or []) if isinstance(x, dict)}
        if name in picked:
            return "Yes"
        return "No" if snap.get("decor") else None
    if key == "addon_dj_lights":
        v = lead.get("dj_lights_addon")
        return None if v is None else ("Yes" if v else "No")
    if key == "addon_dj_smoke":
        v = lead.get("dj_smoke_machine_addon")
        return None if v is None else ("Yes" if v else "No")
    if key == "addon_gift_packaging":
        pk = snap.get("gift_packaging")
        if pk:
            return PACKAGING_KEY_TO_LABEL.get(pk, pk)
        return "No packaging" if snap.get("gifts") else None
    if key == "bill_payment_method":
        # Was missing, so the admin page said "None selected" for every order.
        pm = lead.get("payment_method")
        return _CUSTOMER_PAYMENT_LABELS.get(pm, pm) if pm else None
    if key == "addon_gift_note":
        v = snap.get("gift_thank_you_note")
        return None if v is None else ("Yes" if v else "No")
    if key in ("addon_pinata_bags", "addon_pinata_fillings"):
        return None  # admin-tracked only, no customer-side source

    if key == "bill_grand_total":
        # 2026-09-10, per Shruti — this used to read order_grand_total,
        # which is actually the CART SUBTOTAL BEFORE DISCOUNT (builder.html
        # calls it rawT() internally), not what the customer agreed to pay.
        # client_budget is builder.html's payTotal() — tp() (post-discount)
        # plus any collection fee/packaging/thank-you-note charges — i.e.
        # the real Grand Total. order_grand_total is still used internally
        # (see the live-recalculation block below) to work out how a
        # changed Discount % should move this number.
        v = lead.get("client_budget")
        return str(v) if v is not None else None
    if key == "bill_discount_type":
        # No DB column backs this (it's a purely admin-introduced toggle,
        # 2026-09-25) -- default every booking that has never touched it
        # to "%" so old bookings keep behaving exactly as before.
        return "%"
    if key == "bill_discount_pct":
        v = lead.get("order_discount_pct")
        return str(v) if v is not None else None
    if key == "bill_total_savings":
        v = lead.get("order_total_savings")
        return str(v) if v is not None else None
    if key == "bill_freebies":
        return lead.get("order_freebies_text") or None
    if key == "bill_advance":
        v = lead.get("order_advance")
        return str(v) if v is not None else None
    if key == "bill_balance":
        v = lead.get("order_balance")
        return str(v) if v is not None else None
    if key == "bill_payment_status":
        return None  # admin-tracked only, no DB column for this
    if key == "bill_coupon_code":
        return lead.get("redeemed_coupon_code")
    if key == "bill_reward_won":
        return lead.get("reward_label") or lead.get("reward_type")
    if key == "bill_reward_redeemed":
        return lead.get("redeemed_reward_service")

    return None


# ─── SCHEMAS ──────────────────────────────────────────────────────────────

class FieldUpdateRequest(BaseModel):
    field_key: str
    field_label: Optional[str] = None   # required when adding a NEW custom field
    section: Optional[str] = None       # required when adding a NEW custom field
    customer_choice_override: Optional[str] = ""   # "" = no override, show original
    assigned_value: Optional[str] = ""              # also doubles as "Updated Value" for direct-write fields
    remarks: Optional[str] = ""
    removed: bool = False
    changed_by: str


class StatusUpdateRequest(BaseModel):
    status: str
    non_convert_reason: Optional[str] = ""
    non_convert_reason_other: Optional[str] = ""
    changed_by: str


# ─── LOG SENTENCES ────────────────────────────────────────────────────────

def _log_sentence(field_label: str, change_type: str, old_value, new_value, changed_by: str, changed_at) -> str:
    ts = _to_ist_str(changed_at) or ""
    old_d = old_value if old_value not in (None, "") else "—"
    new_d = new_value if new_value not in (None, "") else "—"
    if change_type == "customer_choice":
        return f'{field_label}: customer choice changed from "{old_d}" to "{new_d}" by {changed_by} on {ts}.'
    if change_type == "assigned_value":
        return f'{field_label}: assigned value changed from "{old_d}" to "{new_d}" by {changed_by} on {ts}.'
    if change_type == "field_value":
        return f'{field_label}: changed from "{old_d}" to "{new_d}" by {changed_by} on {ts} (booking record updated).'
    if change_type == "remarks":
        return f'{field_label}: remarks updated by {changed_by} on {ts}.'
    if change_type == "removed":
        return f'{field_label}: removed by {changed_by} on {ts}.'
    if change_type == "restored":
        return f'{field_label}: restored by {changed_by} on {ts}.'
    if change_type == "field_added":
        return f'{field_label}: added by {changed_by} on {ts}.'
    if change_type == "confirmed_by_parent":
        return f'{field_label}: confirmed by parent as "{new_d}" via the registration page on {ts}.'
    if change_type == "synced_from_sales":
        return f'{field_label}: copied from the Sales panel as "{new_d}" by {changed_by} on {ts}.'
    return f'{field_label}: {change_type} changed from "{old_d}" to "{new_d}" by {changed_by} on {ts}.'


# ─── VALIDATION (Services dropdowns + Billing rules) ──────────────────────

async def _validate_choice_value(key: str, value: str, derived_original: Optional[str], lead: dict):
    if key == "svc_decor" and value not in DROPDOWN_VALUES.get("svc_decor", set()):
        from routers.decor_refs import website_ref_options
        await website_ref_options()
    """Applies to the value about to be saved into Customer's Choice for
    override-based fields. Blank values (= revert to original) always skip
    validation. A value matching the field's current original/derived value
    is always allowed even if it isn't in the dropdown list — this covers
    legacy bookings whose stored text doesn't exactly match today's
    catalogue naming, so a plain re-save (e.g. of remarks) never gets
    blocked."""
    if not value:
        return

    # A host quoted above every tier is stored as "Custom (₹N)" (see
    # _copy_sales_data_to_admin_overrides) — a valid value for Host too.
    if key == "svc_host" and re.fullmatch(r"Custom \(₹[\d,]+(\.\d+)?\)", value or ""):
        pass
    elif key in DROPDOWN_VALUES and value not in DROPDOWN_VALUES[key] and value != derived_original:
        raise HTTPException(status_code=400, detail=f'"{value}" is not a valid option for {CATALOG_BY_KEY[key]["label"]}.')

    if key == "bill_discount_pct":
        try:
            pct = float(value)
        except ValueError:
            raise HTTPException(status_code=400, detail="Discount % must be a number.")
        if pct < 0 or pct > 100:
            raise HTTPException(status_code=400, detail="Discount % cannot exceed 100%.")

    if key == "bill_discount_value":
        try:
            dv = float(value)
        except ValueError:
            raise HTTPException(status_code=400, detail="Discount Amount must be a number.")
        if dv < 0:
            raise HTTPException(status_code=400, detail="Discount Amount cannot be negative.")

    if key == "bill_advance":
        try:
            adv = float(value)
        except ValueError:
            raise HTTPException(status_code=400, detail="Advance Paid must be a number.")
        grand_total = lead.get("client_budget")
        if grand_total is not None and adv > float(grand_total):
            raise HTTPException(status_code=400, detail="Advance Paid cannot exceed the Grand Total.")

    if key in ("addon_rent_tables", "addon_rent_chairs", "addon_rent_kids_chairs", "addon_rent_price", "addon_phys_inv_qty", "addon_phys_inv_price", "addon_gift_pack_qty", "addon_gift_pack_price"):
        try:
            if float(value) < 0:
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=400, detail=f"{CATALOG_BY_KEY[key]['label']} must be a number (0 or more).")

    if key == "event_payment_confirmed_amount":
        try:
            amt = float(value)
        except ValueError:
            raise HTTPException(status_code=400, detail="Event Payment Confirmed must be a number.")
        if amt < 0:
            raise HTTPException(status_code=400, detail="Event Payment Confirmed can't be negative.")

    if key == "bill_coupon_code":
        row = await database.fetch_one(
            "SELECT coupon_id FROM coupons WHERE UPPER(code) = UPPER(:code) AND is_active = TRUE",
            values={"code": value},
        )
        if not row:
            raise HTTPException(status_code=400, detail=f'"{value}" was not found in the list of verified coupon codes.')


GENDER_VALUES = {"Boy", "Girl", "Prefer not to say"}   # mirrors builder.html's #ld-gender select
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _coerce_direct_value(key: str, raw: str):
    """Type-coerces a raw string from the Updated Value input for a
    direct-write (Customer & Event Details) field, or raises a 400 if it's
    not valid for that field's DB column type.

    child_ages/child_genders/child_dobs can hold several comma-joined values
    for multi-child bookings (e.g. "6, 8") — the admin dropdown/date-picker
    only render when there's a single child, so these still accept a
    comma-list here and validate each segment independently
    (2026-08-18, per Shruti — gender dropdown, numeric age, date pickers,
    email/pincode format checks)."""
    raw = (raw or "").strip()
    if raw == "":
        return None
    if key == "kids_count":
        try:
            return int(raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="Kids Count must be a whole number.")
    if key == "event_date":
        # 2026-08-19, per Shruti: "event date is not getting updated" — this
        # used to return the raw 'YYYY-MM-DD' STRING, which asyncpg rejects
        # for a DATE column (leads.event_date is DATE, not TEXT), raising a
        # 500 on every save. Every other direct-write field is a text/int
        # column so a plain string/int coerces fine; date is the one column
        # that needs an actual datetime.date object.
        try:
            return datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="Event Date must be in YYYY-MM-DD format.")
    if key == "event_time":
        try:
            datetime.strptime(raw, "%H:%M")
        except ValueError:
            raise HTTPException(status_code=400, detail="Event Time must be in HH:MM format.")
        return raw
    if key == "email":
        if not _EMAIL_RE.match(raw):
            raise HTTPException(status_code=400, detail="Please enter a valid email address.")
        return raw
    if key == "pincode":
        if not re.fullmatch(r"\d{6}", raw):
            raise HTTPException(status_code=400, detail="Pincode must be exactly 6 digits.")
        return raw
    if key == "child_ages":
        for part in raw.split(","):
            part = part.strip()
            if part and not part.isdigit():
                raise HTTPException(status_code=400, detail=f'Child Age "{part}" must be a whole number.')
        return raw
    if key == "child_genders":
        for part in raw.split(","):
            part = part.strip()
            if part and part not in GENDER_VALUES:
                raise HTTPException(status_code=400, detail=f'"{part}" is not a valid gender option.')
        return raw
    if key == "child_dobs":
        for part in raw.split(","):
            part = part.strip()
            if part:
                try:
                    datetime.strptime(part, "%Y-%m-%d")
                except ValueError:
                    raise HTTPException(status_code=400, detail=f'Child DOB "{part}" must be in YYYY-MM-DD format.')
        return raw
    return raw


# ─── STATUS AUTO-TRANSITION ────────────────────────────────────────────────
# 2026-08-19, per Shruti: "status should change to completed once the event
# date has passed. if the event is cancelled, then the status remains
# cancelled forever." Run lazily (on every list/detail load, not via a
# separate cron job — the backend has no scheduler infra today) — cheap
# enough as a single bulk UPDATE, and it's always fresh by the time an admin
# is actually looking at the page. Only 'Converted' bookings roll forward;
# every other status (including 'Cancelled') is left untouched.
@router.get("/status-options")
async def get_status_options(x_admin_password: Optional[str] = Header(None)):
    """Lets the list/summary page render its quick status dropdown without
    fetching a full booking detail first."""
    _require_admin(x_admin_password)
    return {
        "lead_status_options": LEAD_STATUS_OPTIONS,
        "booking_display_statuses": BOOKING_DISPLAY_STATUSES,
        "non_convert_reason_options": NON_CONVERT_REASON_OPTIONS,
        "non_convert_statuses": sorted(NON_CONVERT_STATUSES),
    }


# ─── LIST ─────────────────────────────────────────────────────────────────
# 2026-08-19, per Shruti: "Create 2 tables on admin panel - 1 for leads, 1
# for bookings." Same endpoint, split by the `kind` param so the frontend
# can fetch each table independently (and show its own "new" count badge —
# "if there are new entries, show a bubble with the number").

SORTABLE_COLUMNS = {"status", "created", "event_date", "modified"}


@router.get("/bookings")
async def list_bookings(kind: str = "lead", q: Optional[str] = None, sort: str = "created", dir: str = "desc",
                        status: Optional[str] = None, limit: int = 200, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    is_booking = kind == "booking"
    where = ["is_booking = :is_booking"]
    values = {"is_booking": is_booking}
    # Calendar (2026-10-28, per Shruti): only the warm statuses, and all of
    # them — the 200-row cap was filled by far-future Re-engage leads.
    if status:
        where.append("status = ANY(:statuses)")
        values["statuses"] = [x.strip() for x in status.split(",") if x.strip()]
    limit = max(1, min(int(limit or 200), 5000))
    # 2026-10-12 — WSR Repeat (past store customer) leads appear only from
    # their show_from date, and never the ones hidden from the team — same
    # rule as the Sales Leads list (routers/sales_leads.py).
    # 2026-10-16, per Shruti — show everything; no scheduled hiding any more.
    if q:
        where.append("(parent_name ILIKE :like OR phone ILIKE :like OR email ILIKE :like OR CAST(lead_id AS TEXT) = :q)")
        values["like"] = f"%{q}%"
        values["q"] = q
    # No SQL-level ORDER BY/LIMIT here — sorting by "status" has to sort on
    # the DISPLAY status (New/Upcoming/Complete/Cancelled for bookings),
    # which for Upcoming/Complete only exists after _booking_display_status()
    # runs in Python (2026-08-19, per Shruti: "give sort on status, created,
    # event date ... applicable for bookings and leads"). Fetches every
    # matching row, computes display status, sorts, THEN slices to 200 — an
    # admin's lead/booking table is expected to stay well within a size where
    # that's cheap; if this table ever grows to tens of thousands of rows,
    # this should move to a SQL-side sort instead.
    rows = await database.fetch_all(
        f"""
        SELECT *
        FROM leads
        WHERE {' AND '.join(where)}
        """,
        values=values,
    )
    enriched = []
    new_count = 0
    _paid = await _paid_lead_ids() if is_booking else set()
    _fb = await _feedback_lead_ids() if is_booking else set()
    for r in rows:
        row = dict(r)
        row["_display_status"] = _booking_display_status(row, row["lead_id"] in _paid, row["lead_id"] in _fb) if is_booking else row["status"]
        if row["_display_status"] == "New":
            new_count += 1
        enriched.append(row)

    # 2026-09-11, per Shruti — "add modified timestamp column ... add a sort
    # functionality on this as well." leads.updated_on alone only moves on a
    # DIRECT-WRITE edit (Customer & Event Details) or a status change — every
    # override edit (Services/Add-ons/Billing & Rewards, remarks, add/remove
    # field) writes to booking_field_overrides + booking_change_log instead
    # and never touches the leads row, so updated_on alone would miss most
    # actual admin edits. Modified is the more recent of the two: leads.
    # updated_on, and this lead's latest booking_change_log entry.
    lead_ids = [row["lead_id"] for row in enriched]
    latest_change = {}
    if lead_ids:
        # Named placeholders per id rather than a single array-bound ANY(:ids)
        # — safer across `databases`/asyncpg versions, and this only ever
        # covers however many leads/bookings matched the search (same size
        # ceiling the sort/slice above already accepts).
        id_params = {f"lid{i}": lid for i, lid in enumerate(lead_ids)}
        placeholders = ", ".join(f":{k}" for k in id_params)
        change_rows = await database.fetch_all(
            f"SELECT lead_id, MAX(changed_at) AS latest FROM booking_change_log WHERE lead_id IN ({placeholders}) GROUP BY lead_id",
            values=id_params,
        )
        latest_change = {r["lead_id"]: r["latest"] for r in change_rows}
    for row in enriched:
        candidates = [v for v in (row.get("updated_on"), latest_change.get(row["lead_id"])) if v is not None]
        row["modified_on"] = max(candidates) if candidates else None

    # 2026-10-03 — how many "To be confirmed" items each row still has
    # pending (badge in the list). Current value = admin override if any,
    # else what the customer picked (same rule as the detail page).
    tbc_keys = ("svc_activities", "svc_pinata", "svc_einvite")
    tbc_ov = {}
    if lead_ids:
        ov_rows = await database.fetch_all(
            f"SELECT lead_id, field_key, customer_choice_override, removed FROM booking_field_overrides "
            f"WHERE lead_id IN ({placeholders}) AND field_key IN ('svc_activities','svc_pinata','svc_einvite')",
            values=id_params,
        )
        for r in ov_rows:
            tbc_ov.setdefault(r["lead_id"], {})[r["field_key"]] = dict(r)
    for row in enriched:
        try:
            snap_r = _parse_snapshot(row.get("builder_snapshot"))
            ovs = tbc_ov.get(row["lead_id"], {})
            cur_r, removed_r = {}, set()
            for k in tbc_keys:
                ov = ovs.get(k)
                cur_r[k] = (ov["customer_choice_override"] if ov and ov["customer_choice_override"]
                            else _derive_original_value(k, row, snap_r))
                if ov and ov["removed"]:
                    removed_r.add(k)
            row["_tbc_pending"] = 0 if row.get("status") == "Cancelled" else \
                sum(1 for t in to_be_confirmed(cur_r, removed_r, snap_r, row) if t["status"] != "confirmed")
            row["_acts_now"] = None if "svc_activities" in removed_r else cur_r.get("svc_activities")
        except Exception:
            logger.exception(f"Lead #{row['lead_id']}: couldn't compute to-be-confirmed items")
            row["_tbc_pending"] = 0

    # 2026-11-19 — spy flag per booking row, so the 🕵️ Spy clues button shows
    # only on spy events. Same rules as _is_spy_booking() (detail page), with
    # the sales-panel check done in one query for all rows.
    if is_booking and lead_ids:
        pb_spy = set()
        sales_ids = {row["lead_id"] for row in enriched if row.get("lead_origin") == "sales_module"}
        if sales_ids:
            try:
                for r in await database.fetch_all(
                        f"SELECT lead_id, activities FROM lead_sales_playbook WHERE lead_id IN ({placeholders})",
                        values=id_params):
                    acts = r["activities"]
                    acts = json.loads(acts) if isinstance(acts, str) else (acts or [])
                    if r["lead_id"] in sales_ids and any((a.get("id") in cat.SPY_ACTIVITY_IDS) for a in acts):
                        pb_spy.add(r["lead_id"])
            except Exception:
                logger.exception("Couldn't read sales activities for the spy flag")
        for row in enriched:
            try:
                snap_r = _parse_snapshot(row.get("builder_snapshot"))
                row["_is_spy"] = (snap_r.get("package_origin") == "spy-basic" or _snapshot_has_spy_activity(snap_r)
                                  or _override_text_has_spy_activity(row.get("_acts_now"))
                                  or row["lead_id"] in pb_spy)
            except Exception:
                row["_is_spy"] = False

    sort_key = sort if sort in SORTABLE_COLUMNS else "created"
    sort_desc = dir != "asc"

    def _sort_val(row):
        if sort_key == "status":
            return row["_display_status"]
        if sort_key == "event_date":
            return row["event_date"]
        if sort_key == "modified":
            return row["modified_on"]
        return row["created_on"]

    # None-safe: always push rows missing the sort value (e.g. no event_date
    # yet) to the end, regardless of asc/desc — reverse=True would otherwise
    # flip them to the front instead.
    with_val = [r for r in enriched if _sort_val(r) is not None]
    without_val = [r for r in enriched if _sort_val(r) is None]
    # Ties (e.g. same Last Modified timestamp) fall back to event date,
    # soonest first (2026-11-13, per Shruti). Python's sort is stable.
    with_val.sort(key=lambda r: (r.get("event_date") is None, str(r.get("event_date") or "")))
    with_val.sort(key=_sort_val, reverse=sort_desc)
    ordered = (with_val + without_val)[:limit]

    out = [{
        "lead_id": row["lead_id"],
        "parent_name": row["parent_name"],
        "phone": row["phone"],
        "email": row["email"],
        "event_date": _date_str(row["event_date"]),
        "city": row["city"],
        "status": row["_display_status"],
        "created_on_ist": _to_ist_str(row["created_on"]),
        "modified_on_ist": _to_ist_str(row["modified_on"]),
        # 2026-09-17, per Shruti — merging the admin Leads tab and the sales
        # module's own list into one browsable list: every row now says
        # where it came from, so the frontend can badge/filter Website vs
        # Sales-team leads and route a click into whichever detail page
        # actually has the right editor for that lead (sales-leads.html's
        # bespoke playbook UI for lead_origin='sales_module', this page's
        # generic field-table editor for everything else).
        "origin": "Sales" if row.get("lead_origin") == "sales_module" else "Website",
        "tbc_pending": row.get("_tbc_pending", 0),
        "is_spy": bool(row.get("_is_spy")),
        # 2026-10-12, per Shruti — Bookings list columns + filters.
        "venue": row.get("venue"), "theme": row.get("theme"),
        "child_ages": row.get("child_ages"), "child_genders": row.get("child_genders"),
        # 2026-10-18 — Sorting Hat party app picks the booking from this list.
        "child_names": row.get("child_names"), "kids_count": row.get("kids_count"),
        "sales_lead": row.get("event_sales_lead"),
        # 2026-10-12, per Shruti — Instagram ad leads from AiSensy
        # (routers/aisensy_webhook.py): source columns + "Instagram" filter.
        "lead_source": row.get("lead_source"),
        "lead_source_platform": row.get("lead_source_platform"),
        "ad_shown": row.get("ad_shown"),
        "lead_generated_ist": _to_ist_str(row.get("lead_generated_at")),
    } for row in ordered]
    if is_booking and out:
        # Grand Total as on the booking page (live pricing), a few at a time.
        sem = asyncio.Semaphore(4)

        async def _gt(r):
            async with sem:
                try:
                    d = await get_booking_detail(r["lead_id"], x_admin_password)
                    for s_ in d.get("sections") or []:
                        for f_ in s_.get("fields") or []:
                            if f_.get("field_key") == "bill_grand_total":
                                v = str(f_.get("customer_choice") or "").replace(",", "").replace("₹", "").strip()
                                r["grand_total"] = float(v) if v else None
                    # Return gifts billed separately count too (2026-11-23, per Shruti).
                    P = d.get("pricing") or {}
                    if P.get("gifts_separate") and P.get("gift_total"):
                        r["gift_total"] = float(P["gift_total"])
                        r["grand_total"] = round((r.get("grand_total") or 0) + r["gift_total"], 2)
                except Exception:
                    logger.exception(f"Lead #{r['lead_id']}: couldn't compute grand total for the list")
                    r["grand_total"] = None
        await asyncio.gather(*[_gt(r) for r in out])
    return {"rows": out, "new_count": new_count}


# ─── DETAIL ───────────────────────────────────────────────────────────────

def _snapshot_has_spy_activity(snap: dict) -> bool:
    """True if builder_snapshot.activities (BAB origin) contains a Spy
    activity, matched by id — see catalogue_data.SPY_ACTIVITY_IDS."""
    acts = (snap or {}).get("activities") or []
    return any((a.get("id") in cat.SPY_ACTIVITY_IDS) for a in acts)


async def _sales_playbook_has_spy_activity(lead_id: int) -> bool:
    """True if the sales panel's own activities list (lead_sales_playbook —
    entirely separate from builder_snapshot, see sales_leads.py's
    _full_detail()) contains a Spy activity, matched by id. Only sales-
    origin leads have a playbook row at all; anything else is a no-op."""
    pb = await database.fetch_one(
        "SELECT activities FROM lead_sales_playbook WHERE lead_id = :id", values={"id": lead_id}
    )
    if not pb:
        return False
    acts = pb["activities"]
    acts = json.loads(acts) if isinstance(acts, str) else (acts or [])
    return any((a.get("id") in cat.SPY_ACTIVITY_IDS) for a in acts)


def _override_text_has_spy_activity(text: Optional[str]) -> bool:
    """True if an admin's own free-text edit of the Activities field (which
    only ever stores names, never ids — see update_booking_field()) names a
    Spy activity."""
    if not text:
        return False
    low = text.lower()
    if cat.SPY_MISSION_NAME_HINT in low:
        return True
    names = {n.strip() for n in text.split(",")}
    return bool(names & cat.SPY_ACTIVITY_NAMES)


async def _is_spy_booking(lead: dict, snap: dict, svc_activities_field: Optional[dict]) -> bool:
    """2026-09-23, per Shruti — "spy themed should be spy in the activities
    ... theme can be anything." Replaces the old theme-substring check
    (admin.html used to gate the Spy Agent Registration card on
    leads.theme.toLowerCase().includes('spy')) with the actual signal: a
    Spy activity actually on the booking, checked across every place one
    can be entered — the website builder, the sales panel, and a manual
    admin edit — OR the booking came from the dedicated Spy package sold on
    the homepage (spy-basic.html), even if that particular booking ended up
    with no individual Spy activity line item.
    """
    if (snap or {}).get("package_origin") == "spy-basic":
        return True
    if _snapshot_has_spy_activity(snap):
        return True
    # The live Activities field, whichever source is currently in effect
    # (admin override takes precedence over the derived original — same
    # precedence _full_detail()'s field-building loop already uses).
    if svc_activities_field and _override_text_has_spy_activity(svc_activities_field.get("customer_choice")):
        return True
    if lead.get("lead_origin") == "sales_module" and await _sales_playbook_has_spy_activity(lead["lead_id"]):
        return True
    return False


# Booking field -> sales panel requirement whose note shows as its Sales remarks.
SALES_REMARK_KEYS = {
    "svc_decor": "decor", "svc_host": "host", "svc_dj": "music", "svc_photo": "photographer",
    "svc_einvite": "einvite_type", "einvite_save_the_date": "save_the_date", "svc_pinata": "pinata_type",
    "svc_cake": "cake", "svc_gifts": "return_gifts", "addon_gift_packaging": "packaging",
    "addon_gift_note": "return_gift_tags", "addon_pinata_bags": "pinata_bags", "addon_pinata_fillings": "pinata_fillings",
    "addon_rent_tables": "rentals", "addon_phys_inv_qty": "physical_invites",
}


@router.get("/bookings/{lead_id}")
async def get_booking_detail(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)

    try:
        from routers.decor_refs import website_ref_options
        await website_ref_options()   # website-uploaded decors in the Decor dropdown (2026-11-09)
    except Exception:
        pass
    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead_row:
        raise HTTPException(status_code=404, detail="Booking not found.")
    lead = dict(lead_row)
    snap = _parse_snapshot(lead.get("builder_snapshot"))

    override_rows = await database.fetch_all(
        "SELECT * FROM booking_field_overrides WHERE lead_id = :id",
        values={"id": lead_id},
    )
    overrides = {r["field_key"]: dict(r) for r in override_rows}

    sections = {s: [] for s in SECTIONS}

    # Venue Handover / Packup times typed in the sales panel (2026-10-05).
    pb_times = {}
    try:
        pb_t = await database.fetch_one(
            "SELECT venue_handover_time, packup_time, packup_strict FROM lead_sales_playbook WHERE lead_id = :id",
            values={"id": lead_id})
        if pb_t:
            pb_times = {k: (str(pb_t[k])[:5] if pb_t[k] else None) for k in EVENT_TIMING_FIELDS}
            pb_times["packup_strict"] = pb_t["packup_strict"] or None
    except Exception:
        logger.exception(f"Lead #{lead_id}: couldn't read sales-panel event times")
    # Notes typed in the sales panel (2026-10-12) — shown until edited here.
    pb_notes = {}
    try:
        pb_n = await database.fetch_one(
            f"SELECT {', '.join(PLAYBOOK_NOTE_FIELDS)} FROM lead_sales_playbook WHERE lead_id = :id",
            values={"id": lead_id})
        if pb_n:
            pb_notes = {k: ((pb_n[k] or "").strip() or None) for k in PLAYBOOK_NOTE_FIELDS}
    except Exception:
        logger.exception(f"Lead #{lead_id}: couldn't read sales-panel notes")

    for f in FIELD_CATALOG:
        key = f["key"]
        ov = overrides.get(key)
        is_direct = key in DIRECT_WRITE_FIELDS
        is_read_only = key in READ_ONLY_FIELDS
        derived = None if f.get("admin_only") else _derive_original_value(key, lead, snap)
        if key in EVENT_TIMING_FIELDS or key == "packup_strict":
            derived = pb_times.get(key)
        if key in PLAYBOOK_NOTE_FIELDS:
            derived = pb_notes.get(key)

        if is_direct:
            # "Current Value" always mirrors the live `leads` column — never
            # frozen to a pre-edit snapshot. Previously this froze at the
            # first edit (showing "Aditya" forever even after a save changed
            # it to "Janani"), which made a successful edit look like it
            # hadn't landed (2026-08-18, per Shruti — renamed from "Customer's
            # Choice" to "Current Value" for the same reason).
            customer_choice = derived
            updated_value = ov["assigned_value"] if ov else derived
            # "Original" is the OPPOSITE: it must freeze forever at whatever
            # the customer actually typed at checkout, and never move again —
            # _update_direct_field() already captures that snapshot into
            # customer_choice_override the moment before the first-ever edit
            # overwrites the `leads` column, it just wasn't being read back
            # out here. Before this fix, "Original" used the same live
            # `derived` value as Current Value, so it silently tracked every
            # edit too (2026-08-19, per Shruti — reported as "Original: J"
            # right after a Parent Name edit, when the true original was
            # "Aditya"). No override row yet = nothing has ever overwritten
            # the column = the live value IS still the original.
            original_value = ov["customer_choice_override"] if ov else derived
        else:
            customer_choice = (ov["customer_choice_override"] if ov and ov["customer_choice_override"] else derived)
            updated_value = ov["assigned_value"] if ov else None
            original_value = derived   # sourced from the immutable booking snapshot — never mutated by an override

        # 2026-10-05, per Shruti — a spy activity includes a Signature host at
        # no extra cost: with no host picked, show Premium pre-selected
        # (compute_billing prices it ₹0 as "included with ...").
        host_included_note = None
        if key == "svc_host" and not customer_choice and not (ov and ov["removed"]):
            acts_f = next((x for x in sections.get("Services", []) if x["field_key"] == "svc_activities"), None)
            spy_by = cat.spy_host_included_by(acts_f["customer_choice"]) if acts_f and not acts_f["removed"] else None
            if spy_by:
                customer_choice = cat.SPY_INCLUDED_HOST_TIER
                host_included_note = f"Included with {spy_by} (no extra cost)"

        sections[f["section"]].append({
            "field_key": key,
            "label": f["label"],
            "admin_only": bool(f.get("admin_only")),
            "is_custom": False,
            "is_direct_write": is_direct,
            "read_only": is_read_only,
            "choice_editable": (not is_direct) and (not is_read_only),
            "updated_editable": not is_read_only,
            "has_override": bool(ov),
            "options": DROPDOWN_OPTIONS.get(key),
            "multi_options": MULTI_OPTIONS.get(key),
            "multi_with_qty": key in MULTI_WITH_QTY,
            # Items the customer got FREE at checkout (the Tattoo Station unlocked
            # by the discount slabs) — shown as locked "Freebie" rows, not editable.
            "locked_items": (freebie_activity_names(snap) or None) if key == "svc_activities" else None,
            "placeholder": ASSIGNED_PLACEHOLDERS.get(key),
            "original_value": original_value,
            "customer_choice": customer_choice,
            "assigned_value": updated_value,
            "remarks": (ov["remarks"] if ov else None) or host_included_note,
            "removed": bool(ov["removed"]) if ov else False,
            "updated_by": ov["updated_by"] if ov else None,
            "updated_at_ist": _to_ist_str(ov["updated_at"]) if ov else None,
        })

    # ─── Grand Total / Balance Due auto-calculation ────────────────────────
    # 2026-08-19, per Shruti: "fix the grand total now, it should be
    # autocalculated." 2026-09-10: it followed Discount % only. 2026-09-21
    # (Image 3/6): "grand total not changing even after making changes at the
    # admin side like changing category of the host, adding music, changing
    # the discount %" and "upon adding gifts, the final amount did not
    # change" — so Grand Total now follows EVERY change on this page.
    #
    # 2026-09-24, per Shruti — REWRITTEN FROM SCRATCH: "the total of all
    # activities selected minus the discount ... irrespective of the source
    # of lead creation." The previous version priced every change as a
    # DIFFERENCE from leads.builder_snapshot, which broke for sales-
    # originated bookings whose snapshot doesn't reliably describe what was
    # actually booked (see booking_pricing.py's module docstring for the
    # full story — it caused both an over-count and, from an attempted
    # fix, an under-count). booking_pricing.compute_billing() now prices
    # the booking FRESH every time from whatever is currently selected
    # (service tiers, music add-ons, activities, gifts + their packaging /
    # note fees) — Total MRP — then applies Discount % to get Grand Total.
    # No more snapshot, no more deltas, nothing to fall out of sync. The
    # line items travel with the response so the page can show its working
    # (Total MRP's "items", Grand Total's "extra_items").
    #
    # Balance Due = Grand Total − Advance Paid, using each field's live
    # value (so it follows all of the above, and any Advance override).
    def _money(s):
        if s in (None, ""):
            return None
        try:
            return float(str(s).replace(",", "").replace("₹", "").strip())
        except ValueError:
            return None

    def _num_str(v):
        return str(int(v)) if v == int(v) else str(round(v, 2))

    all_fields = {f["field_key"]: f for fl in sections.values() for f in fl}
    billing_fields = {f["field_key"]: f for f in sections.get("Billing & Rewards", [])}
    grand_total_field = billing_fields.get("bill_grand_total")
    total_mrp_field = billing_fields.get("bill_total_mrp")
    grand_total_val = _money(grand_total_field.get("customer_choice")) if grand_total_field else None

    discount_field = billing_fields.get("bill_discount_pct")
    discount_pct_val = _money(discount_field.get("customer_choice")) if discount_field else None
    discount_type_field = billing_fields.get("bill_discount_type")
    discount_type_val = discount_type_field.get("customer_choice") if discount_type_field else None
    discount_value_field = billing_fields.get("bill_discount_value")
    discount_value_val = _money(discount_value_field.get("customer_choice")) if discount_value_field else None

    pricing = None
    if grand_total_field is not None:
        pricing = compute_billing(
            lead, snap,
            {k: f.get("customer_choice") for k, f in all_fields.items()},
            {k for k, f in all_fields.items() if f.get("removed")},
            discount_pct_val,
            discount_type=discount_type_val,
            discount_value=discount_value_val,
        )
    if pricing:
        grand_total_val = pricing["grand_total"]
        grand_total_field["customer_choice"] = _num_str(grand_total_val)
        # 2026-11-04, per Shruti — keep leads.client_budget (what the
        # dashboard's Party Value / revenue boxes read) equal to the live
        # Grand Total shown on the booking.
        try:
            _cb = lead.get("client_budget")
            # A ₹0 total with priced items is a broken discount — never save
            # that back as the agreed amount (it would keep the total at ₹0).
            if (lead.get("is_booking") and not (float(grand_total_val) <= 0 < float(pricing["total_mrp"] or 0))
                    and (_cb is None or abs(float(_cb) - float(grand_total_val)) > 0.5)):
                await database.execute(
                    "UPDATE leads SET client_budget = :v WHERE lead_id = :id",
                    values={"v": round(float(grand_total_val), 2), "id": lead_id})
        except Exception:
            pass
        grand_total_field["mrp"] = pricing["total_mrp"]
        grand_total_field["discount_pct"] = pricing["discount_pct"]
        grand_total_field["discount_amt"] = pricing["discount_amt"]
        grand_total_field["extra_items"] = pricing["extra_items"]
        # bill_discount_pct's own Current Value stays whatever the admin
        # typed there — it's only the SOURCE OF TRUTH when Discount Type
        # is "%"; when it's "value" the % shown next to Grand Total above
        # (discount_pct, from pricing) is the back-computed equivalent
        # instead, so the two don't have to be kept in sync by hand.
        # 2026-10-05, per Shruti — "total savings is blank, can you
        # calculate that as well": live = Total MRP − Grand Total (the
        # discount, flat or %). The figure captured at checkout (which also
        # counted freebies) is kept alongside for reference.
        savings_field = billing_fields.get("bill_total_savings")
        if savings_field is not None:
            savings_field["checkout_value"] = savings_field.get("customer_choice")
            savings_field["customer_choice"] = _num_str(round(float(pricing["discount_amt"] or 0), 2))
        if total_mrp_field is not None:
            total_mrp_field["customer_choice"] = _num_str(pricing["total_mrp"])
            total_mrp_field["items"] = pricing["items"]
            total_mrp_field["unpriced"] = pricing["unpriced"]

    advance_val = _money(billing_fields.get("bill_advance", {}).get("customer_choice"))
    balance_field = billing_fields.get("bill_balance")
    if balance_field is not None and grand_total_val is not None:
        computed_balance = grand_total_val - (advance_val or 0)
        display = _num_str(computed_balance)
        balance_field["customer_choice"] = display
        balance_field["original_value"] = display

    # 2026-09-21, per Shruti (Image 4): until the team has confirmed the
    # advance actually arrived (Payment Status = Advance Paid Verified or
    # Complete), the sub-note below (admin.html) flags it as not yet
    # confirmed. 2026-09-22: the label itself used to flip to "Advance
    # Pending" too, but that was dropped as redundant with the sub-note.
    pay_status_field = billing_fields.get("bill_payment_status")
    advance_confirmed = ((pay_status_field or {}).get("customer_choice") in ADVANCE_CONFIRMED_STATUSES)
    adv_field = billing_fields.get("bill_advance")
    if adv_field is not None:
        adv_field["advance_confirmed"] = advance_confirmed

    # Custom (admin-added) fields not in the predefined catalog
    for key, ov in overrides.items():
        if key in CATALOG_BY_KEY or not ov.get("is_custom"):
            continue
        section = ov.get("section") or "Add-ons"
        if section not in sections:
            sections[section] = []
        sections[section].append({
            "field_key": key,
            "label": ov.get("field_label") or key,
            "admin_only": True,
            "is_custom": True,
            "is_direct_write": False,
            "read_only": False,
            "choice_editable": True,
            "updated_editable": True,
            "has_override": True,
            "options": None,
            "placeholder": None,
            "original_value": None,
            "customer_choice": ov["customer_choice_override"] or None,
            "assigned_value": ov["assigned_value"],
            "remarks": ov["remarks"],
            "removed": bool(ov["removed"]),
            "updated_by": ov["updated_by"],
            "updated_at_ist": _to_ist_str(ov["updated_at"]),
        })

    # Sales remarks — read-only column next to Remarks (2026-11-13, per
    # Shruti): what came over from the sales panel at conversion
    # (booking_field_overrides.sales_remarks, migration 086) plus the sales
    # panel's current note for that service, read live so later edits show.
    # Remarks stays for what the team types on the booking page.
    try:
        _pbr = await database.fetch_one("SELECT requirements FROM lead_sales_playbook WHERE lead_id = :id",
                                        values={"id": lead_id})
        _reqs = (json.loads(_pbr["requirements"]) if isinstance(_pbr["requirements"], str) else _pbr["requirements"]) if _pbr else {}
    except Exception:
        logger.exception(f"Lead #{lead_id}: couldn't read sales notes for Sales remarks")
        _reqs = {}
    for _fl in sections.values():
        for _f in _fl:
            _ov = overrides.get(_f["field_key"]) or {}
            stored = (_ov.get("sales_remarks") or "").strip()
            rk = SALES_REMARK_KEYS.get(_f["field_key"])
            _r = (_reqs or {}).get(rk) if rk else None
            live = (str(_r.get("customization") or "").strip() if isinstance(_r, dict) else "")
            if live and stored and live not in stored:
                txt = f"{stored}\nUpdated on the sales panel: {live}"
            else:
                txt = stored or live
            _f["sales_remarks"] = txt or None

    log_rows = await database.fetch_all(
        "SELECT * FROM booking_change_log WHERE lead_id = :id ORDER BY changed_at ASC",
        values={"id": lead_id},
    )
    change_log = [
        {
            "field_key": r["field_key"],
            "field_label": r["field_label"],
            "change_type": r["change_type"],
            "old_value": r["old_value"],
            "new_value": r["new_value"],
            "changed_by": r["changed_by"],
            "changed_at_ist": _to_ist_str(r["changed_at"]),
            "sentence": _log_sentence(r["field_label"] or r["field_key"], r["change_type"], r["old_value"], r["new_value"], r["changed_by"], r["changed_at"]),
        }
        for r in log_rows
    ]

    is_booking = bool(lead.get("is_booking"))
    is_spy_booking = is_booking and await _is_spy_booking(lead, snap, all_fields.get("svc_activities"))
    # 2026-09-25, per Shruti — "if I choose the Custom Pinata design
    # option, it should be flagged in red ... as a task to be completed in
    # the admin panel": Custom Design has no fixed price/production, so it
    # always needs manual follow-up. "Current value" here covers both the
    # customer's own original pick and anything the admin has since set.
    pending_custom_pinata = (all_fields.get("svc_pinata", {}).get("customer_choice") == "Custom Design")
    # 2026-10-02, per Shruti — "the user had input custom activities in sales
    # module. these are not reflected on the bookings page. they should show
    # up in the same manner as on sales page - the yellow strip with a
    # message that action needs to be taken on these." Free-text activities
    # the sales panel couldn't pick from the catalogue
    # (lead_sales_playbook.new_activity_suggestions).
    sales_activity_requests = []
    try:
        _pb = await database.fetch_one(
            "SELECT new_activity_suggestions FROM lead_sales_playbook WHERE lead_id = :id", values={"id": lead_id})
        if _pb and _pb["new_activity_suggestions"]:
            _raw = _pb["new_activity_suggestions"]
            _raw = json.loads(_raw) if isinstance(_raw, str) else _raw
            sales_activity_requests = [
                {"text": x.get("text"), "added_by": x.get("added_by")}
                for x in (_raw or []) if isinstance(x, dict) and (x.get("text") or "").strip()
            ]
    except Exception:
        logger.exception(f"Lead #{lead_id}: couldn't read sales custom-activity requests")

    return {
        "lead_id": lead_id,
        "is_booking": is_booking,
        "is_spy_booking": is_spy_booking,
        "lead_source": lead.get("lead_source"),   # editable on the booking page (2026-10-17)
        "party_token": __import__("routers.party_page", fromlist=["party_token"]).party_token(lead["lead_id"]),   # full digital party page (2026-12-14)
        "sales_lead": lead.get("event_sales_lead"),   # editable on the booking page (2026-12-07)
        "pending_custom_pinata": pending_custom_pinata,
        # Read-only computed status for a booking (New/Upcoming/Complete/
        # Cancelled); the raw editable pipeline status for a lead.
        "status": _booking_display_status(lead, lead_id in (await _paid_lead_ids()), lead_id in (await _feedback_lead_ids())) if is_booking else lead.get("status"),
        # 2026-08-19, per Shruti follow-up — see _is_locked(): true once a
        # booking is Cancelled or a lead is Not Interested/DND. The frontend
        # renders every field row read-only and hides Save/Remove/+Add Field
        # when this is set; update_booking_field() enforces it server-side too.
        "locked": _is_locked(is_booking, lead.get("status")),
        "non_convert_reason": lead.get("non_convert_reason"),
        "non_convert_reason_other": lead.get("non_convert_reason_other"),
        "lead_status_options": LEAD_STATUS_OPTIONS,
        "non_convert_reason_options": NON_CONVERT_REASON_OPTIONS,
        "created_on_ist": _to_ist_str(lead.get("created_on")),
        "invoice_number": lead.get("invoice_number"),
        "invoice_sent_at_ist": _to_ist_str(lead.get("invoice_sent_at")) if lead.get("invoice_sent_at") else None,
        # Whether the booking emails actually went out (migration 033) — a Gmail
        # failure used to be visible only in the Railway log.
        "email_status": {
            kind: {
                "status": lead.get(f"{kind}_email_status"),
                "error": lead.get(f"{kind}_email_error"),
                "at_ist": _to_ist_str(lead.get(f"{kind}_email_at")) if lead.get(f"{kind}_email_at") else None,
            } for kind in ("customer", "team")
        },
        "advance_confirmed": advance_confirmed,
        "sales_activity_requests": sales_activity_requests,
        # A sales lead's quote lives in the sales panel until it's converted
        # (2026-10-31, per Shruti) — shown read-only on the lead page.
        "sales_quote": (await _sales_quote_for(lead_id)) if not is_booking else None,
        "pricing": ({"subtotal": pricing["subtotal"], "checkout_total": pricing["checkout_total"],
                     "total_mrp": pricing["total_mrp"], "discount_pct": pricing["discount_pct"],
                     "discount_amt": pricing["discount_amt"], "extra_items": pricing["extra_items"],
                     "quote_adjustment": pricing.get("quote_adjustment") or 0,
                     "quote_adjustment_manual": pricing.get("quote_adjustment_manual") or 0,
                     "items": pricing["items"], "unpriced": pricing["unpriced"],
                     "line_quotes_set": pricing.get("line_quotes_set", False),
                     "gifts_separate": pricing.get("gifts_separate"),
                     "gift_items": pricing.get("gift_items"), "gift_total": pricing.get("gift_total")} if pricing else None),
        "gift_order": _gift_order_payload(lead, snap, pricing),
        # 2026-10-03, per Shruti — "To be confirmed" items for ops (price-on-
        # request activities, Custom Design piñata / e-invite).
        "to_be_confirmed": to_be_confirmed(
            {k: f.get("customer_choice") for k, f in all_fields.items()},
            {k for k, f in all_fields.items() if f.get("removed")},
            snap, lead,
        ),
        "sections": [{"section": s, "fields": sections[s]} for s in sections],
        "change_log": change_log,
    }


# ─── UPDATE A FIELD ───────────────────────────────────────────────────────

async def _update_direct_field(lead_id: int, key: str, body: FieldUpdateRequest, lead: dict, existing, who: str):
    """Customer & Event Details fields: Updated Value writes straight into
    the matching `leads` column. Customer's Choice is frozen (captured from
    whatever was in that column right before the FIRST-ever edit) and never
    touched again, so it keeps showing the true original submission."""
    label = CATALOG_BY_KEY[key]["label"]
    section = CATALOG_BY_KEY[key]["section"]

    coerced = _coerce_direct_value(key, body.assigned_value)
    new_remarks = (body.remarks or "").strip()

    old_value_display = _display_value(lead.get(key))
    new_value_display = _display_value(coerced)

    frozen_original = existing["customer_choice_override"] if existing else old_value_display
    old_remarks = existing["remarks"] if existing else None

    now = datetime.utcnow()
    log_entries = []
    if old_value_display != new_value_display:
        log_entries.append(("field_value", old_value_display, new_value_display, now))
    if (old_remarks or None) != (new_remarks or None):
        log_entries.append(("remarks", old_remarks, new_remarks or None, now))

    # The one place this page writes to the real booking record.
    await database.execute(f"UPDATE leads SET {key} = :val WHERE lead_id = :lead_id", values={"val": coerced, "lead_id": lead_id})

    if existing:
        await database.execute(
            """
            UPDATE booking_field_overrides
            SET assigned_value = :av, remarks = :rm, updated_by = :by, updated_at = :now
            WHERE lead_id = :lead_id AND field_key = :key
            """,
            values={"av": new_value_display, "rm": new_remarks or None, "by": who, "now": now, "lead_id": lead_id, "key": key},
        )
    else:
        await database.execute(
            """
            INSERT INTO booking_field_overrides
                (lead_id, field_key, field_label, section, customer_choice_override,
                 assigned_value, remarks, removed, is_custom, updated_by, updated_at)
            VALUES
                (:lead_id, :key, :label, :section, :cco, :av, :rm, FALSE, FALSE, :by, :now)
            """,
            values={
                "lead_id": lead_id, "key": key, "label": label, "section": section,
                "cco": frozen_original, "av": new_value_display, "rm": new_remarks or None,
                "by": who, "now": now,
            },
        )

    for change_type, old_v, new_v, ts in log_entries:
        await database.execute(
            """
            INSERT INTO booking_change_log
                (lead_id, field_key, field_label, change_type, old_value, new_value, changed_by, changed_at)
            VALUES
                (:lead_id, :key, :label, :change_type, :old_v, :new_v, :by, :ts)
            """,
            values={
                "lead_id": lead_id, "key": key, "label": label, "change_type": change_type,
                "old_v": old_v, "new_v": new_v, "by": who, "ts": ts,
            },
        )

    # field_label + the actual old/new values ride along on the response so
    # the admin page can pop up a specific "Parent Name: Aditya → Janani"
    # confirmation instead of a bare "Saved." (2026-08-18, per Shruti).
    if log_entries:
        try:
            from routers.event_team import INVITE_SYNC_KEYS, schedule_refresh
            if key in INVITE_SYNC_KEYS:
                schedule_refresh(lead_id)   # update the team's calendar invites (2026-11-29)
        except Exception:
            logger.exception(f"Lead #{lead_id}: invite refresh hook failed")
    return {
        "success": True, "field_key": key, "field_label": label, "changes_logged": len(log_entries),
        "log_entries": [{"change_type": ct, "old_value": ov_, "new_value": nv} for ct, ov_, nv, ts in log_entries],
    }


# 2026-09-22, per Shruti — "add a new sheet in the google sheet with serial
# no., event name (child's name, gender, age, location), theme, list of
# services (comma separated), date, venue and the photos link. One event
# can have multiple photos link as well." Pushed to a new "Event Photos" tab
# via the same Apps Script webhook the rest of the site already posts to
# (see google_sheet_webhook.js's "update_event_photos" action) — upserts by
# Lead ID (carried as a trailing internal column on that tab, past the
# requested columns, so it doesn't disturb the layout Shruti asked for) so
# re-saving this field updates the same row instead of piling up duplicates.
async def _push_event_photos_to_sheet(lead_id: int, lead: dict, snap: dict, photos_value: str) -> None:
    if not settings.GOOGLE_SHEET_WEBHOOK_URL:
        logger.warning("GOOGLE_SHEET_WEBHOOK_URL not set — skipping Event Photos sheet update")
        return

    def _first(csv_val) -> str:
        return str(csv_val or "").split(",")[0].strip()

    # "Event Name (Child's name, Gender, Age, Location)" — location = City,
    # same field admin.html's own summary card uses for "Address". Only the
    # first child is used for multi-child bookings (this is a quick-ID
    # column, not the full record — admin.html itself has the rest).
    # 2026-11-16: the standard event name, "Ishani F8 Ghatkopar" (event_naming.py).
    from event_naming import event_name as _std_event_name
    event_name = _std_event_name(lead)

    cols = _sheet_service_columns(snap)
    services = ", ".join(label for key, label in [
        ("decor", "Decor"), ("pinata", "Pinata"), ("return_gifts", "Return Gifts"),
        ("music", "Music"), ("host", "Host"), ("activities", "Activities"),
        ("photography", "Photography"), ("einvite", "E-Invite"),
    ] if cols.get(key))

    event_date = lead.get("event_date")
    payload = {
        "action":      "update_event_photos",
        "lead_id":     lead_id,
        "event_name":  event_name,
        "theme":       lead.get("theme") or "",
        "services":    services,
        "event_date":  event_date.isoformat() if event_date else "",
        "venue":       lead.get("venue") or "",
        "photos_link": photos_value or "",
    }
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            r = await client.post(settings.GOOGLE_SHEET_WEBHOOK_URL, json=payload)
        logger.info(f"Lead #{lead_id}: Event Photos sheet update → {r.status_code}")
    except Exception as exc:
        logger.error(f"Lead #{lead_id}: Event Photos sheet update failed — {exc}")


def _quote_gap(pricing: Optional[dict]) -> float:
    """Sum of (list − sales quote) over the lines quoted below list."""
    if not pricing or not pricing.get("line_quotes_set"):
        return 0.0
    return round(sum(max(0.0, float(i.get("amount") or 0) - float(i["quote"]))
                     for i in pricing.get("items") or [] if i.get("quote") is not None), 2)


@router.post("/bookings/{lead_id}/field")
async def update_booking_field(lead_id: int, body: FieldUpdateRequest, x_admin_password: Optional[str] = Header(None)):
    """2026-12-30, per Shruti (#1520 — art station removed, its ₹1,000 gap
    stayed in the discount, so the ventriloquist's ₹7,000 showed as ₹6,000;
    "this has happened earlier as well"): when a change takes a quoted line
    off the bill, its below-list gap comes out of the stored discount too."""
    _require_admin(x_admin_password)
    pricey = body.field_key.startswith(("svc_", "addon_")) and not body.field_key.startswith("bill_")
    before = None
    if pricey:
        try:
            before = await get_booking_detail(lead_id, x_admin_password)
        except Exception:
            before = None
    out = await _update_booking_field(lead_id, body, x_admin_password)
    if before and (before.get("pricing") or {}).get("line_quotes_set"):
        try:
            after = await get_booking_detail(lead_id, x_admin_password)
            drop = round(_quote_gap(before.get("pricing")) - _quote_gap(after.get("pricing")), 2)
            f = {x["field_key"]: x for sec in after.get("sections") or [] for x in sec.get("fields") or []}
            dtype = str((f.get("bill_discount_type") or {}).get("customer_choice") or "").lower()
            from booking_pricing import money
            cur = money((f.get("bill_discount_value") or {}).get("customer_choice"))
            if drop > 0.005 and dtype == "value" and cur:
                new = max(0.0, round(cur - drop, 2))
                await _update_booking_field(lead_id, FieldUpdateRequest(
                    field_key="bill_discount_value", customer_choice_override=f"{new:g}", assigned_value="",
                    remarks=(f.get("bill_discount_value") or {}).get("remarks") or "",
                    changed_by=f"{body.changed_by} (auto: quoted item removed)"), x_admin_password)
                logger.info(f"Lead #{lead_id}: discount {cur} → {new} (quote gap of removed lines {drop})")
        except Exception:
            logger.exception(f"Lead #{lead_id}: couldn't re-sync the discount after {body.field_key}")
    return out


async def _update_booking_field(lead_id: int, body: FieldUpdateRequest, x_admin_password: Optional[str] = None):

    if not body.changed_by or not body.changed_by.strip():
        raise HTTPException(status_code=400, detail="changed_by is required.")
    who = body.changed_by.strip()

    key = body.field_key
    if key in READ_ONLY_FIELDS:
        raise HTTPException(status_code=400, detail=f"{CATALOG_BY_KEY[key]['label']} is system-calculated and can't be edited here.")

    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead_row:
        raise HTTPException(status_code=404, detail="Booking not found.")
    lead = dict(lead_row)

    # 2026-08-19, per Shruti follow-up: "if a booking is marked as cancelled,
    # no further updates can be done on the values of the booking. same for
    # leads that are marked as not converted." Enforced here (not just in the
    # frontend) since this is the one endpoint that actually writes field
    # values — status changes (which can un-lock a lead) go through a
    # separate endpoint and are deliberately NOT gated by this check.
    if _is_locked(bool(lead.get("is_booking")), lead.get("status")):
        raise HTTPException(status_code=400, detail="This record is locked — cancelled bookings and non-converted leads can no longer be edited.")

    snap = _parse_snapshot(lead.get("builder_snapshot"))

    existing = await database.fetch_one(
        "SELECT * FROM booking_field_overrides WHERE lead_id = :lead_id AND field_key = :key",
        values={"lead_id": lead_id, "key": key},
    )

    if key in DIRECT_WRITE_FIELDS:
        return await _update_direct_field(lead_id, key, body, lead, existing, who)

    # ─── Override-based fields: Services / Add-ons / Billing & Rewards / custom ───
    is_new_custom = key not in CATALOG_BY_KEY
    label = body.field_label or (CATALOG_BY_KEY.get(key, {}).get("label")) or key
    section = body.section or (CATALOG_BY_KEY.get(key, {}).get("section")) or "Add-ons"

    if is_new_custom and not existing and not body.field_label:
        raise HTTPException(status_code=400, detail="field_label is required when adding a new custom field.")

    new_customer_choice = (body.customer_choice_override or "").strip()
    new_assigned = (body.assigned_value or "").strip()
    new_remarks = (body.remarks or "").strip()

    derived_original = None if CATALOG_BY_KEY.get(key, {}).get("admin_only") else _derive_original_value(key, lead, snap)

    # 2026-09-21, per Shruti (Image 5): a freebie unlocked through the discount
    # slabs (the Tattoo Station) is not editable — it can't be dropped from the
    # activities list or have the whole field removed.
    if key == "svc_activities":
        locked = freebie_activity_names(snap)
        if locked:
            kept = {n for n, _q in _parse_csv_names(new_customer_choice)}
            if body.removed or (new_customer_choice and any(n not in kept for n in locked)):
                raise HTTPException(
                    status_code=400,
                    detail=f"{', '.join(locked)} is a free booking unlocked through the discount slabs and can't be removed or changed here.",
                )

    await _validate_choice_value(key, new_customer_choice, derived_original, lead)

    old_customer_choice_stored = existing["customer_choice_override"] if existing else None
    old_assigned = existing["assigned_value"] if existing else None
    old_remarks = existing["remarks"] if existing else None
    old_removed = bool(existing["removed"]) if existing else False

    old_customer_choice_display = old_customer_choice_stored if old_customer_choice_stored else derived_original
    new_customer_choice_display = new_customer_choice if new_customer_choice else derived_original

    now = datetime.utcnow()
    log_entries = []

    if not existing and is_new_custom:
        log_entries.append(("field_added", None, label, now))

    if old_customer_choice_display != new_customer_choice_display:
        log_entries.append(("customer_choice", old_customer_choice_display, new_customer_choice_display, now))
    if (old_assigned or None) != (new_assigned or None):
        log_entries.append(("assigned_value", old_assigned, new_assigned or None, now))
    if (old_remarks or None) != (new_remarks or None):
        log_entries.append(("remarks", old_remarks, new_remarks or None, now))
    if old_removed != body.removed:
        log_entries.append(("removed" if body.removed else "restored", None, None, now))

    if existing:
        await database.execute(
            """
            UPDATE booking_field_overrides
            SET customer_choice_override = :cco, assigned_value = :av, remarks = :rm,
                removed = :removed, field_label = :label, section = :section,
                updated_by = :by, updated_at = :now
            WHERE lead_id = :lead_id AND field_key = :key
            """,
            values={
                "cco": new_customer_choice or None, "av": new_assigned or None, "rm": new_remarks or None,
                "removed": body.removed, "label": label, "section": section,
                "by": who, "now": now,
                "lead_id": lead_id, "key": key,
            },
        )
    else:
        await database.execute(
            """
            INSERT INTO booking_field_overrides
                (lead_id, field_key, field_label, section, customer_choice_override,
                 assigned_value, remarks, removed, is_custom, updated_by, updated_at)
            VALUES
                (:lead_id, :key, :label, :section, :cco, :av, :rm, :removed, :is_custom, :by, :now)
            """,
            values={
                "lead_id": lead_id, "key": key, "label": label, "section": section,
                "cco": new_customer_choice or None, "av": new_assigned or None, "rm": new_remarks or None,
                "removed": body.removed, "is_custom": is_new_custom, "by": who, "now": now,
            },
        )

    for change_type, old_v, new_v, ts in log_entries:
        await database.execute(
            """
            INSERT INTO booking_change_log
                (lead_id, field_key, field_label, change_type, old_value, new_value, changed_by, changed_at)
            VALUES
                (:lead_id, :key, :label, :change_type, :old_v, :new_v, :by, :ts)
            """,
            values={
                "lead_id": lead_id, "key": key, "label": label, "change_type": change_type,
                "old_v": old_v, "new_v": new_v, "by": who, "ts": ts,
            },
        )

    # 2026-09-22, per Shruti — the one field on this page that DOES push to
    # the Google Sheet (see _push_event_photos_to_sheet above). Skipped on
    # a clear/remove — no point creating an "Event Photos" row for an event
    # that doesn't have a link yet.
    if key == "event_photos_link" and not body.removed and new_customer_choice:
        await _push_event_photos_to_sheet(lead_id, lead, snap, new_customer_choice)

    # Notes are shared with the sales panel (2026-10-12): keep its copy in
    # step so both pages always show the same text.
    if key in PLAYBOOK_NOTE_FIELDS:
        try:
            await database.execute(
                f"UPDATE lead_sales_playbook SET {key} = :v WHERE lead_id = :id",
                values={"v": (None if body.removed else (new_customer_choice or None)), "id": lead_id})
        except Exception:
            logger.exception(f"Lead #{lead_id}: couldn't copy {key} back to the sales panel")

    if log_entries:
        try:
            from routers.event_team import INVITE_SYNC_KEYS, schedule_refresh
            if key in INVITE_SYNC_KEYS:
                schedule_refresh(lead_id)   # update the team's calendar invites (2026-11-29)
        except Exception:
            logger.exception(f"Lead #{lead_id}: invite refresh hook failed")
    return {
        "success": True, "field_key": key, "field_label": label, "changes_logged": len(log_entries),
        "log_entries": [{"change_type": ct, "old_value": ov_, "new_value": nv} for ct, ov_, nv, ts in log_entries],
    }


async def _log_status_change(lead_id: int, old_v, new_v, who: str, now):
    if old_v == new_v:
        return
    await database.execute(
        """
        INSERT INTO booking_change_log
            (lead_id, field_key, field_label, change_type, old_value, new_value, changed_by, changed_at)
        VALUES
            (:lead_id, 'status', 'Status', 'field_value', :old_v, :new_v, :by, :ts)
        """,
        values={"lead_id": lead_id, "old_v": old_v, "new_v": new_v, "by": who, "ts": now},
    )


# ─── LEAD STATUS UPDATE ─────────────────────────────────────────────────────
# 2026-08-19, per Shruti's follow-up — this now ONLY applies to lead rows
# (is_booking=FALSE): the pipeline dropdown + non-conversion reason. A
# booking row is rejected here with a 400 (item 3: "convert to booking and
# save status buttons are not eligible for confirmed bookings") — use
# /cancel instead, the only write action a booking row ever gets.
# 2026-08-19, per Shruti follow-up — shared by both the dedicated /convert
# endpoint AND update_lead_status() below when "Converted" is picked from
# the status dropdown ("add converted to the status dropdown for leads ...
# if a lead is converted, move it to the bookings tab. maintain edit history
# ... converted marked by whom"). Single source of truth for the actual
# is_booking flip so both entry points log identically.
def _compose_sales_decor_value(pb_decor: dict) -> Optional[str]:
    """Reconstructs this page's Decor Customer's Choice string ("<theme> -
    <tier>" / a std-tier name / "Custom Design") from the sales panel's
    decor requirement ({selected: <tier or "Others">, theme_name: <theme
    or None>}) -- the forward direction of what _resolve_decor_override()
    above does in reverse for the email. Returns None only when nothing
    was selected at all."""
    tier = (pb_decor or {}).get("selected")
    theme_name = (pb_decor or {}).get("theme_name")
    if not tier:
        return None
    if theme_name:
        theme_match = _THEMES_BY_NAME.get(theme_name)
        if theme_match and tier in cat.DECOR_TIER_META and tier in theme_match.get("tierPhotos", {}):
            return f"{theme_name} - {tier}"
    std_name = _STD_DECOR_NAMES.get(tier)
    if std_name:
        return std_name
    # "Others" with a design picked from the decor options (2026-11-03, #21:
    # Mermaid - Premium) -> that design.
    for oid in ((pb_decor or {}).get("_option_ids") or []):
        o = cat.decor_option(oid)
        if o and o.get("theme") and o.get("tier"):
            v = f"{o['theme']} - {o['tier']}"
            if v in DROPDOWN_VALUES.get("svc_decor", set()):
                return v
    return "Custom Design"  # "Others", or a theme/tier combo that doesn't actually exist


# Spy Mission Stations/activities package pricing (2026-09-23, per Shruti --
# "spy is priced at Rs. 1500 per child x 45 kids for Swati. in general, it
# is 1500 x #kids, with minimum billing of 25k"). Flat per-kid rate with a
# floor, replacing whatever Sales typed for the individual Spy-flagged
# activity line items -- see _compute_ideal_subtotal() below.
SPY_PACKAGE_RATE_PER_KID = 1500
SPY_PACKAGE_MIN_BILL = 25000


def _spy_package_price(kids_count: Optional[int]) -> float:
    return max(SPY_PACKAGE_MIN_BILL, SPY_PACKAGE_RATE_PER_KID * (kids_count or 0))


def _compute_ideal_subtotal(req: dict, activities: list, kids_count: Optional[int],
                             decor_cc: Optional[str], dj_cc: Optional[str],
                             pinata_cc: Optional[str], photo_cc: Optional[str],
                             is_spy: bool) -> Optional[float]:
    """2026-09-23, per Shruti -- "don't import the earlier value like that
    ... ideally the total should be [real catalogue prices] ... we have
    negotiated it to [X], so the pending amount is to be shown as
    discount." Same shape as sales_leads._estimate_total() (sum of each
    requirements category's cost + addons, plus activities), but swaps in
    the real catalogue price for any category this sync already resolved
    a valid Customer's Choice value for (decor/DJ/piñata/photography tier,
    e-invite tier) instead of trusting Sales' own typed 'cost' -- that
    number is sometimes already a negotiated/discounted figure, which
    otherwise silently becomes the PRE-discount subtotal with no visible
    discount. Categories with no catalogue signal at all (Host -- see this
    module's docstring above) keep using Sales' typed cost, same as
    before. Spy activities price as one flat package (see
    _spy_package_price() above) instead of summing Sales' own per-item
    prices for just the Spy-flagged activities. Returns None if nothing
    here amounts to anything (mirrors _estimate_total()'s all-zero case)."""
    def _req(key):
        v = req.get(key)
        return v if isinstance(v, dict) else {}

    def _addons_total(r: dict) -> float:
        total = 0.0
        for addon in (r.get("addons") or []):
            try:
                total += float(addon.get("price") or 0)
            except (TypeError, ValueError):
                pass
        return total

    def _cost_plus_addons(key: str, catalogue_price: Optional[float] = None) -> float:
        r = _req(key)
        base = catalogue_price
        if base is None:
            try:
                base = float(r.get("cost")) if r.get("cost") is not None else 0.0
            except (TypeError, ValueError):
                base = 0.0
        return float(base) + _addons_total(r)

    total = 0.0
    total += _cost_plus_addons("decor", DECOR_PRICES.get(decor_cc) if decor_cc else None)
    total += _cost_plus_addons("host")  # no catalogue tier signal available from Sales
    total += _cost_plus_addons("music", cat.DJ_TIER_PRICES.get(dj_cc) if dj_cc else None)
    total += _cost_plus_addons("pinata_type", cat.PINATA_TIER_PRICES.get(pinata_cc) if pinata_cc else None)
    total += _cost_plus_addons("photographer", cat.PHOTO_TIER_PRICES.get(photo_cc) if photo_cc else None)
    ei = _req("einvite_type")
    total += _cost_plus_addons("einvite_type", cat.EINVITE_TIER_PRICES.get(ei.get("selected")) or cat.EINVITE_TIER_PRICES_OLD.get(ei.get("selected")))
    total += _cost_plus_addons("save_the_date")

    # Any other requirements category this function doesn't special-case
    # yet -- kept generic so nothing Sales enters silently drops out,
    # exactly the fallback _estimate_total() always used.
    KNOWN = {"decor", "host", "music", "pinata_type", "photographer", "einvite_type", "save_the_date"}
    # Return gifts (+ packaging / tags) are billed separately from the event
    # since 2026-10-02 — see the Return Gift Order box / migration 039.
    GIFT_KEYS = {"return_gifts", "packaging", "return_gift_tags"}
    for key, r in req.items():
        if key in KNOWN or key in GIFT_KEYS or not isinstance(r, dict):
            continue
        total += _cost_plus_addons(key)

    # Activities -- Spy-flagged items price as one flat package; anything
    # else keeps Sales' own per-item price exactly like _estimate_total().
    for a in (activities or []):
        if a.get("id") in cat.SPY_ACTIVITY_IDS:
            continue  # priced below as one flat package, not per item
        try:
            price = float(a.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        total += price if a.get("flat") else price * (kids_count or 1)
    if is_spy:
        total += _spy_package_price(kids_count)

    return round(total, 2) if total else None


# ─── SALES → BOOKING: one-time copy of sales panel data into admin overrides ──
# 2026-09-23, per Shruti — "sync without a button. when we convert sales to
# a booking, copy all data to admin. post ythat the user can edit as
# required. all fields selected in admin like decor, activitie, invite etc.
# should be selected in admin booking as well" (follow-up to the T&C/Event
# Schedule/Grand Total ask a few edits above). Runs ONCE, automatically, at
# the exact moment _do_convert_lead() flips a lead to a booking — never on
# a button press, never again afterward (every field it writes is a normal
# booking_field_overrides row, so admin can freely edit/remove it through
# the usual Save button on this page afterward).
#
# Value-format notes (why some sales selections become a real dropdown
# value here and some can only become a remark):
#   - Decor: sales stores {selected: <tier>, theme_name: <theme or ''>} —
#     composed into this page's "<theme> - <tier>" / std-tier-name format,
#     the forward direction of what _resolve_decor_override() does above.
#   - Music/Photography: sales shows friendlier tier labels (MUSIC_LABELS/
#     PHOTO_LABELS in routers/sales_leads.py, e.g. "Music Essential") for
#     the same underlying Classic/Premium/Signature tiers this page uses —
#     reversed back here.
#   - Pinata: sales' "Custom" == this page's "Custom Design"; every other
#     name already matches verbatim.
#   - Host: the sales panel never captures a Premium/Signature tier for
#     Host at all (just a cost + free-text customization) — there is
#     nothing valid to put in Customer's Choice, so only the customization
#     note (if any) is copied, as a remark.
#   - E-Invite: same story — sales' einvite_type is a Static/Video+Reminder
#     PRICING tier, not one of this page's ~25 actual invite designs, so it
#     can't become a valid Customer's Choice value either. The tier, Save
#     the Date add-on, and the E-Invite Details block (pickup time, venue,
#     RSVP, instructions) are copied into Remarks instead, since otherwise
#     that detail isn't visible anywhere on this page at all.
# Every field is skipped if an override already exists for it (defensive —
# a lead can only convert once, so this should never actually fire, but it
# keeps the helper safe to re-run and it never clobbers a real edit).
async def _copy_sales_data_to_admin_overrides(lead_id: int, who: str) -> None:
    from routers.sales_leads import _estimate_total, MUSIC_LABELS, PHOTO_LABELS  # lazy: sales_leads imports FROM admin at module level

    pb = await database.fetch_one(
        "SELECT requirements, activities, event_schedule, notes_special_instructions, "
        "notes_changes_updates, terms_conditions FROM lead_sales_playbook WHERE lead_id = :id",
        values={"id": lead_id},
    )
    if not pb:
        return  # not a sales-originated lead — nothing to copy

    def _j(v):
        if v is None:
            return None
        return json.loads(v) if isinstance(v, str) else v

    req = _j(pb["requirements"]) or {}
    activities = _j(pb["activities"]) or []
    schedule = _j(pb["event_schedule"]) or []
    _kc = await database.fetch_one("SELECT kids_count FROM leads WHERE lead_id = :id", values={"id": lead_id})
    kids_count_for_band = (_kc and _kc["kids_count"]) or 0

    existing_rows = await database.fetch_all(
        "SELECT field_key FROM booking_field_overrides WHERE lead_id = :id", values={"id": lead_id},
    )
    already = {row["field_key"] for row in existing_rows}

    now = datetime.utcnow()
    prefix = f"[{who}, {_to_ist_short_str(now)}]"

    def _req(key):
        v = req.get(key)
        return v if isinstance(v, dict) else {}

    to_write = []  # (key, customer_choice_override, remarks)

    # ── Decor ──
    d = dict(_req("decor"))
    d["_option_ids"] = [x for x in (_req("decor_options").get("ids") or []) if isinstance(x, str)]
    decor_cc = _compose_sales_decor_value(d)
    if decor_cc and decor_cc not in DROPDOWN_VALUES.get("svc_decor", set()):
        decor_cc = None
    if "svc_decor" not in already:
        remark = f"{prefix} {d['customization']}" if d.get("customization") else None
        if decor_cc or remark:
            to_write.append(("svc_decor", decor_cc, remark))
    # ── Tables & chairs on rent (2026-10-25) ──
    rent = _req("rentals")
    for _key, _v in (("addon_rent_tables", rent.get("tables")), ("addon_rent_chairs", rent.get("chairs")),
                     ("addon_rent_kids_chairs", rent.get("kids_chairs")),
                     ("addon_rent_table_cover", rent.get("cover")), ("addon_rent_notes", rent.get("customization")),
                     ("addon_rent_price", rent.get("cost"))):
        if _key not in already and _v not in (None, "", 0):
            to_write.append((_key, str(int(_v)) if isinstance(_v, float) and _v.is_integer() else str(_v), None))
    # ── Physical invites (2026-10-25) ──
    pinv = _req("physical_invites")
    for _key, _v in (("addon_phys_inv_qty", pinv.get("qty")), ("addon_phys_inv_notes", pinv.get("customization")),
                     ("addon_phys_inv_price", pinv.get("cost"))):
        if _key not in already and _v not in (None, "", 0):
            to_write.append((_key, str(int(_v)) if isinstance(_v, float) and _v.is_integer() else str(_v), None))
    # ── Decor add-ons (2026-10-24) — Cake Table / Age Light / Cutouts ──
    picked_da = {str(a.get("name")) for a in (d.get("addons") or []) if isinstance(a, dict)}
    for _key, _name, _p in DECOR_ADDONS:
        if _key not in already and _name in picked_da:
            to_write.append((_key, "Yes", None))
    # Custom decor items (2026-11-13) — name + price typed on the sales panel.
    _cust_da = [dict({"name": str(a["name"]).strip(), "price": a.get("price")}, **({"photo": a["photo_token"]} if a.get("photo_token") else {}))
                for a in (d.get("addons") or [])
                if isinstance(a, dict) and a.get("custom") and str(a.get("name") or "").strip()]
    if "addon_decor_custom" not in already and _cust_da:
        to_write.append(("addon_decor_custom", json.dumps(_cust_da), None))
    # Host profile picked on the sales page (2026-11-30) — for the digital party page.
    _hp = [str(x) for x in (_req("host").get("profiles") or []) if x]
    if "host_profiles" not in already and _hp:
        to_write.append(("host_profiles", ",".join(_hp), None))

    # ── Activities (multi-select — comma-joined names, same as this page's
    # own multi-select Save). 2026-09-25, per Shruti — no more generic
    # "Copied from the Sales panel" boilerplate; remarks only flag an
    # activity whose sales-typed price doesn't match today's catalogue
    # price (a real negotiation), same rule as E-Invite below. ──
    if "svc_activities" not in already and activities:
        valid_names = {o["value"] for o in ACTIVITY_OPTIONS}
        names = [a.get("name") for a in activities if a.get("name") in valid_names]
        negotiated_bits = []
        for a in activities:
            name = a.get("name")
            if name not in valid_names:
                continue
            cat_price = ACTIVITY_PRICES.get(name)
            standard = cat_price[0] if isinstance(cat_price, tuple) else cat_price
            sales_price = a.get("price")
            # Sports Engagement: list price by headcount band (2026-10-17).
            _band = cat.banded_activity_price(name, a.get("qty") or kids_count_for_band)
            if _band:
                if sales_price is not None and cat.engagement_from_price(name) == float(sales_price or 0):
                    sales_price = None
                standard = _band
            # Price-on-request activities have no standard price (0) — their
            # quoted price goes to the To be confirmed card instead (below).
            if standard and sales_price is not None:
                try:
                    if round(float(sales_price), 2) != round(float(standard), 2):
                        negotiated_bits.append(f"{name}: negotiated ₹{sales_price} (standard ₹{standard})")
                except (TypeError, ValueError):
                    pass
        # Per-activity kids counts from the sales panel (2026-10-05) — this
        # page prices activities for the whole # Kids, so note the real split
        # for ops (e.g. "Spy Treasure Hunt: 70 kids; Slime Making: 10 kids").
        kids_total = None
        try:
            _k = await database.fetch_val("SELECT kids_count FROM leads WHERE lead_id = :id", values={"id": lead_id})
            kids_total = int(_k) if _k is not None else None
        except Exception:
            kids_total = None
        for a in activities:
            if a.get("name") in valid_names and not a.get("flat") and a.get("qty") not in (None, ""):
                try:
                    q = int(float(a["qty"]))
                except (TypeError, ValueError):
                    continue
                if q != kids_total:
                    negotiated_bits.append(f"{a['name']}: {q} kids")
        remark = f"{prefix} " + "; ".join(negotiated_bits) if negotiated_bits else None
        if names:
            to_write.append(("svc_activities", ", ".join(names), remark))
        else:
            # Custom activities go to the To be confirmed card instead (below).
            raw = ", ".join(a.get("name", "") for a in activities if a.get("name") and not a.get("custom"))
            if raw:
                to_write.append(("svc_activities", None, remark or f"{prefix} {raw}"))

    # ── Host ──
    # 2026-09-25, per Shruti (booking #9) — "the host selected in the sales
    # panel was not migrated. Ideally, for values less than 10k, select the
    # classic tier and add Rs. 8000 in the remark and 2000 rs. should come
    # in the discount field. similarly, for amounts above 10k, the premium
    # option should be selected." The sales panel only ever captures a
    # manually-quoted Host COST (reqHostRow() in sales-leads.html — no tier
    # picker there), never a tier name, so there was no dropdown value to
    # migrate at all before this — it silently fell back to remarks-only,
    # which is the bug she's reporting. cat.HOST_TIER_PRICES only has two
    # tiers today (Premium ₹10,000 / Signature ₹15,000 — the old Classic/
    # Premium/Signature three-tier list was simplified to these two on
    # 2026-08-19), so "classic" here means the cheaper of the two, i.e.
    # Premium — her ₹8,000/₹10,000/₹2,000 example only makes sense against
    # Premium's ₹10,000 catalogue price (10,000 − 8,000 = 2,000).
    if "svc_host" not in already:
        h = _req("host")
        cost = h.get("cost")
        cost_f = None
        if cost is not None:
            try:
                cost_f = float(cost)
            except (TypeError, ValueError):
                cost_f = None
        if cost_f is not None:
            # 2026-10-01, per Shruti: the next tier UP from the quote
            # (cat.host_tier_for_quote) — same rule as the sales panel's
            # breakup. Above every tier: a "Custom (₹N)" value priced at N.
            host_tier = cat.host_tier_for_quote(cost_f) or cat.custom_host_label(cost_f)
            tier_price = cat.HOST_TIER_PRICES.get(host_tier)
            remark_bits = [f"₹{_num_str(cost_f)}"]
            if h.get("customization"):
                remark_bits.append(h["customization"])
            to_write.append(("svc_host", host_tier, f"{prefix} " + " · ".join(remark_bits)))
            # The gap between what was actually quoted and the assigned
            # tier's catalogue price becomes a flat (₹) booking discount —
            # never overwrites a discount the admin may already have set.
            if tier_price is not None and cost_f < tier_price                     and "bill_discount_type" not in already and "bill_discount_value" not in already:
                gap = round(tier_price - cost_f, 2)
                to_write.append(("bill_discount_type", "value", None))
                to_write.append(("bill_discount_value", _num_str(gap),
                                  f"{prefix} Host negotiated ₹{_num_str(cost_f)} vs. {host_tier} catalogue ₹{_num_str(tier_price)}"))
        elif cat.spy_host_included_by(activities):
            # 2026-10-05, per Shruti — a spy activity includes a Signature
            # host at no extra cost (priced ₹0 by compute_billing).
            spy_by = cat.spy_host_included_by(activities)
            bits = [f"Included with {spy_by} (no extra cost)"]
            if h.get("customization"):
                bits.append(h["customization"])
            to_write.append(("svc_host", cat.SPY_INCLUDED_HOST_TIER, f"{prefix} " + " · ".join(bits)))
        elif h.get("customization"):
            to_write.append(("svc_host", None, f"{prefix} {h['customization']}"))

    # ── Music (DJ) ──
    m = _req("music")
    music_rev = {v: k for k, v in MUSIC_LABELS.items()}
    dj_cc = music_rev.get(m.get("selected"))
    if dj_cc and dj_cc not in DROPDOWN_VALUES.get("svc_dj", set()):
        dj_cc = None
    if "svc_dj" not in already:
        bits = []
        if m.get("customization"):
            bits.append(m["customization"])
        addon_names = [a.get("name") for a in (m.get("addons") or []) if a.get("name")]
        if addon_names:
            bits.append("Add-ons: " + ", ".join(addon_names))
        remark = f"{prefix} {' · '.join(bits)}" if bits else None
        if dj_cc or remark:
            to_write.append(("svc_dj", dj_cc, remark))

    # ── Pinata ──
    p = _req("pinata_type")
    raw = p.get("selected")
    pinata_cc = "Custom Design" if raw == "Custom" else raw
    if pinata_cc and pinata_cc not in DROPDOWN_VALUES.get("svc_pinata", set()):
        pinata_cc = None
    if "svc_pinata" not in already:
        if pinata_cc:
            to_write.append(("svc_pinata", pinata_cc, None))

    # ── Photography ──
    ph = _req("photographer")
    photo_rev = {v: k for k, v in PHOTO_LABELS.items()}
    photo_cc = photo_rev.get(ph.get("selected"))
    if photo_cc and photo_cc not in DROPDOWN_VALUES.get("svc_photo", set()):
        photo_cc = None
    if "svc_photo" not in already:
        if photo_cc:
            to_write.append(("svc_photo", photo_cc, None))

    # ── E-Invite: tier -> svc_einvite's Current Value (it's a pricing tier,
    # not one of the website's design names, but showing it beats "No
    # selection"); Save the Date / pickup time / venue / RSVP / instructions
    # each get their own admin field (einvite_*), copied straight across
    # instead of bundled into one remarks note. svc_einvite's remarks are
    # reserved for an actual negotiated price. ──
    ei = _req("einvite_type")
    if "svc_einvite" not in already:
        tier = ei.get("selected")
        if tier:
            standard = cat.EINVITE_TIER_PRICES.get(tier) or cat.EINVITE_TIER_PRICES_OLD.get(tier)
            cost = ei.get("cost")
            remark = None
            if standard is not None and cost is not None:
                try:
                    if round(float(cost), 2) != round(float(standard), 2):
                        remark = f"{prefix} Negotiated price: ₹{cost} (standard ₹{standard})"
                except (TypeError, ValueError):
                    pass
            to_write.append(("svc_einvite", tier, remark))

    std = _req("save_the_date")
    if "einvite_save_the_date" not in already and std.get("selected"):
        val = std["selected"]
        if std.get("cost") is not None:
            val = f"{val} (₹{std['cost']})"
        to_write.append(("einvite_save_the_date", val, None))

    details = _req("einvite_details")
    if details:
        if "einvite_pickup_time" not in already and details.get("pickup_time"):
            val = details["pickup_time"] + (" (shown on invite)" if details.get("show_pickup_on_invite") else " (internal only)")
            to_write.append(("einvite_pickup_time", val, None))
        if "einvite_venue" not in already and details.get("venue"):
            to_write.append(("einvite_venue", details["venue"], None))
        if "einvite_rsvp" not in already:
            rsvp = ", ".join(x for x in [details.get("rsvp_name"), details.get("rsvp_mobile")] if x)
            if rsvp:
                to_write.append(("einvite_rsvp", rsvp, None))

    # ── Cake (2026-10-07) — "Chocolate 2kg" + the sales quote for it ──
    cake = _req("cake")
    cake_txt = (cake.get("selected") or "").strip()
    if cake_txt.lower() in ("no", "none"):
        cake_txt = ""
    try:
        cake_cost = float(cake.get("cost")) if cake.get("cost") not in (None, "") else None
    except (TypeError, ValueError):
        cake_cost = None
    if "svc_cake" not in already and (cake_txt or cake_cost):
        to_write.append(("svc_cake", cake_txt or "Cake",
                         f"{prefix} {cake['customization']}" if cake.get("customization") else None))
    if "svc_cake_price" not in already and cake_cost:
        to_write.append(("svc_cake_price", f"{cake_cost:g}", None))

    # ── Return gifts (2026-10-23, per Shruti: gifts picked on the sales panel
    # weren't reaching the booking). "Name x10, Name x5" — the format the
    # booking's gift picker saves; per-gift prices go to bill_line_quotes
    # (see _copy_sales_line_quotes).
    rg_list = [g for g in (_req("return_gifts").get("selected_gifts") or []) if isinstance(g, dict) and g.get("name")]
    if "svc_gifts" not in already and rg_list:
        parts = []
        for g in rg_list:
            try:
                q = int(float(g.get("quantity") or 0))
            except (TypeError, ValueError):
                q = 0
            parts.append(f"{g['name']} x{q}" if q > 1 else str(g["name"]))
        to_write.append(("svc_gifts", ", ".join(parts), None))

    act_notes = (_req("activity_notes").get("customization") or "").strip()
    if "activities_notes" not in already and act_notes:
        to_write.append(("activities_notes", act_notes, None))

    if details:
        if "einvite_instructions" not in already and details.get("instructions"):
            to_write.append(("einvite_instructions", details["instructions"], None))

    # ── Terms & Conditions (new admin field) — T&C text as Customer's
    # Choice, sales' own notes as Remarks (2026-09-23, per Shruti: "add a
    # new T&C field ... for all data moved from sales to admin, add a
    # prefix"; the NOTES/CLIENT SPECIAL INSTRUCTIONS fields from the sales
    # panel land here too since this is the only free-text admin field
    # they naturally belong in — they already flow to the confirmation
    # email separately, see _resolve_decor_override's neighbours above). ──
    if "terms_conditions" not in already:
        tc = (pb["terms_conditions"] or "").strip()
        notes = " ".join(x.strip() for x in [pb["notes_special_instructions"], pb["notes_changes_updates"]] if x and x.strip())
        cc = tc or None  # shown to the customer as-is -- see comment above
        remark = f"{prefix} {notes}" if notes else None
        if cc or remark:
            to_write.append(("terms_conditions", cc, remark))

    # ── Event Schedule (new admin field) ──
    # 2026-09-23 per Shruti: "we don't need remarks here. also, the schedule
    # needs to be similar to sales, same 2 column format." -- Sales stores
    # each row as {time, item} and prints them as two table columns
    # (sales-lead-print.html). We mirror that as tab-separated lines (two
    # columns) instead of a "time — item" sentence, and no remark/provenance
    # note at all.
    if "event_schedule_text" not in already and schedule:
        lines = []
        for it in schedule:
            t = (it.get("time") or "").strip()
            i = (it.get("item") or "").strip()
            if not (t or i):
                continue
            lines.append(f"{t}\t{i}" if (t and i) else (t or i))
        if lines:
            to_write.append(("event_schedule_text", "\n".join(lines), None))

    for key, cc, remark in to_write:
        cat_entry = CATALOG_BY_KEY.get(key, {})
        _vals = {
            "lead_id": lead_id, "key": key,
            "label": cat_entry.get("label", key), "section": cat_entry.get("section", "Services"),
            "cco": cc, "rm": remark, "by": who, "now": now,
        }
        # Sales notes go to Sales remarks (2026-11-13); before migration 086
        # is run, fall back to Remarks so a conversion never fails.
        try:
            await database.execute(
                """
                INSERT INTO booking_field_overrides
                    (lead_id, field_key, field_label, section, customer_choice_override,
                     assigned_value, sales_remarks, removed, is_custom, updated_by, updated_at)
                VALUES
                    (:lead_id, :key, :label, :section, :cco, NULL, :rm, FALSE, FALSE, :by, :now)
                """, values=_vals)
        except Exception:
            logger.exception(f"Lead #{lead_id}: sales_remarks column missing? (run migration 086) — using Remarks")
            await database.execute(
                """
                INSERT INTO booking_field_overrides
                    (lead_id, field_key, field_label, section, customer_choice_override,
                     assigned_value, remarks, removed, is_custom, updated_by, updated_at)
                VALUES
                    (:lead_id, :key, :label, :section, :cco, NULL, :rm, FALSE, FALSE, :by, :now)
                """, values=_vals)
        await database.execute(
            """
            INSERT INTO booking_change_log
                (lead_id, field_key, field_label, change_type, old_value, new_value, changed_by, changed_at)
            VALUES
                (:lead_id, :key, :label, 'synced_from_sales', NULL, :new_v, :by, :now)
            """,
            values={
                "lead_id": lead_id, "key": key, "label": cat_entry.get("label", key),
                "new_v": cc or remark, "by": who, "now": now,
            },
        )

    # ── Price-on-request activities priced by sales (2026-10-03, per
    # Shruti — "give option to the sales person to add the pricing"): the
    # price typed on the sales panel pre-fills that activity's line in the
    # booking's To be confirmed card (still Pending — ops confirms
    # availability with the vendor), so it's already in the Total MRP and
    # ops sees what was quoted. Never overwrites a price already saved there.
    try:
        from booking_pricing import POR_ACTIVITY_NAMES
        por_prices = {}
        for a in activities:
            name = a.get("name")
            try:
                price = float(a.get("price")) if a.get("price") not in (None, "") else None
            except (TypeError, ValueError):
                price = None
            if name in POR_ACTIVITY_NAMES and price:
                por_prices[name] = price
        # Custom activities (2026-10-07, per Shruti) — "if the price is given
        # - add that to the quote as well to the booking. Shruti can review it
        # later": each becomes a "custom:<name>" To be confirmed item, its
        # sales price (flat, or per child × kids) already in Total MRP.
        customs = {}
        valid_names_all = {o["value"] for o in ACTIVITY_OPTIONS}
        _kids_c = None
        for a in activities:
            if not a.get("custom") or not (a.get("name") or "").strip():
                continue
            if a.get("name") in valid_names_all:
                continue   # typed as custom but it IS a catalogue activity — already in svc_activities
            if _kids_c is None:
                try:
                    _kids_c = int(await database.fetch_val("SELECT kids_count FROM leads WHERE lead_id = :id", values={"id": lead_id}) or 0)
                except Exception:
                    _kids_c = 0
            try:
                unit = float(a.get("price")) if a.get("price") not in (None, "") else None
            except (TypeError, ValueError):
                unit = None
            try:
                qty = int(float(a["qty"])) if a.get("qty") not in (None, "") else (_kids_c or 1)
            except (TypeError, ValueError):
                qty = _kids_c or 1
            flat = bool(a.get("flat", True))
            price = (unit if flat else unit * qty) if unit else None
            how = (f"₹{unit:,.0f} flat" if flat else f"{qty} kids × ₹{unit:,.0f}") if unit else "no price yet"
            customs[a["name"].strip()] = {"price": price, "photo": a.get("photo_token"),
                                          "note": f"Custom activity from sales ({a.get('added_by') or who}): {how}"}
        if por_prices or customs:
            lead_now = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
            state = tbc_state(dict(lead_now)) if lead_now else {}
            changed = False
            for name, c in customs.items():
                key = f"custom:{name}"
                if key in state:
                    continue
                state[key] = {"custom": True, "name": name, "photo": c.get("photo"), "status": "pending", "price": c["price"],
                              "note": c["note"], "by": who, "at": _to_ist_str(now)}
                changed = True
            for name, price in por_prices.items():
                key = f"act:{name}"
                if (state.get(key) or {}).get("price") is not None:
                    continue
                state[key] = {"status": "pending", "price": price,
                              "note": f"Price quoted by sales: ₹{price:,.0f}", "by": who, "at": _to_ist_str(now)}
                changed = True
            if changed:
                await database.execute(
                    "UPDATE leads SET tbc_items = CAST(:v AS JSONB) WHERE lead_id = :id",
                    values={"v": json.dumps(state), "id": lead_id},
                )
    except Exception:
        logger.exception(f"Lead #{lead_id}: couldn't carry price-on-request prices into To be confirmed")

    # ── Grand Total: only if this booking never had a real checkout total
    # (order_grand_total is NULL for every sales-entered booking) — set it
    # so booking_pricing.recompute_grand_total() (otherwise a no-op
    # without it, see its docstring) has a real starting point and Grand
    # Total/Balance Due on this page start reflecting everything selected
    # above. Discount % is never set directly here: recompute_grand_total()
    # already derives it live from the gap between this subtotal and
    # leads.client_budget (the amount actually agreed with the customer),
    # so forcing a stored discount value here would risk double-counting.
    #
    # 2026-09-23, per Shruti — "don't import the earlier value like that
    # ... ideally the total should be [real catalogue prices] ... we have
    # negotiated it to [X]. so the pending amount ... to be shown as
    # discount" — same logic for every lead converting to a booking, not
    # just this one. See _compute_ideal_subtotal() above: it swaps in the
    # real catalogue price wherever this sync resolved a valid dropdown
    # value, and prices Spy activities as one flat package. The plain
    # Sales-typed sum (_estimate_total(), unchanged) is kept as a floor —
    # never LOWER the subtotal below what Sales themselves recorded.
    lead_row = await database.fetch_one(
        "SELECT order_grand_total, kids_count, builder_snapshot FROM leads WHERE lead_id = :id", values={"id": lead_id},
    )
    if lead_row and lead_row["order_grand_total"] is None:
        kids_count = lead_row["kids_count"]
        sales_total = _estimate_total(req, activities, kids_count)
        is_spy = any((a.get("id") in cat.SPY_ACTIVITY_IDS) for a in activities)
        ideal_total = _compute_ideal_subtotal(
            req, activities, kids_count, decor_cc, dj_cc, pinata_cc, photo_cc, is_spy,
        )
        grand = max(sales_total or 0.0, ideal_total or 0.0) or None
        if grand:
            await database.execute(
                "UPDATE leads SET order_grand_total = :v WHERE lead_id = :id",
                values={"v": grand, "id": lead_id},
            )

            # 2026-09-24, per Shruti -- test booking (decor 18k + Spy 45 kids
            # @1500/kid = 67.5k + e-invite 500 = 86000) showed Grand Total as
            # 103500 on the booking page instead. Cause:
            # booking_pricing.recompute_grand_total() prices every admin-page
            # value as a DIFFERENCE from leads.builder_snapshot, and sales-
            # originated bookings never populate builder_snapshot at all (see
            # this module's docstring above) -- so svc_decor/svc_dj/
            # svc_pinata/svc_photo/svc_activities, the very overrides this
            # sync just wrote, permanently look like brand-new admin
            # additions on top of `grand`, EVERY time the page loads (not a
            # one-time glitch). Seed builder_snapshot with exactly what's
            # already priced into `grand` above so the live recompute has a
            # real baseline and shows zero delta for these until the admin
            # actually changes something. Never overwrites a real snapshot
            # (only runs when there wasn't one already).
            if not lead_row["builder_snapshot"]:
                snap: dict = {}

                def _tier_entry(cc, price_map, name_field):
                    if not cc:
                        return None
                    p = price_map.get(cc)
                    return {name_field: cc, "p": p} if p is not None else None

                d_entry = _tier_entry(decor_cc, DECOR_PRICES, "n")
                if d_entry:
                    snap["decor"] = d_entry
                dj_entry = _tier_entry(dj_cc, cat.DJ_TIER_PRICES, "tier")
                if dj_entry:
                    snap["dj"] = dj_entry
                pinata_entry = _tier_entry(pinata_cc, cat.PINATA_TIER_PRICES, "n")
                if pinata_entry:
                    snap["pinata"] = pinata_entry
                photo_entry = _tier_entry(photo_cc, cat.PHOTO_TIER_PRICES, "tier")
                if photo_entry:
                    snap["photo"] = photo_entry

                if activities:
                    spy_items = [a for a in activities if a.get("id") in cat.SPY_ACTIVITY_IDS]
                    spy_share = (_spy_package_price(kids_count) / len(spy_items)) if spy_items else 0.0
                    acts_snap = []
                    for a in activities:
                        name = a.get("name")
                        if not name or a.get("custom"):
                            continue   # custom activities live on the To be confirmed card (2026-10-08)
                        if a.get("id") in cat.SPY_ACTIVITY_IDS:
                            acts_snap.append({"id": a.get("id"), "n": name, "p": round(spy_share, 2)})
                        else:
                            try:
                                price = float(a.get("price") or 0)
                            except (TypeError, ValueError):
                                price = 0.0
                            acts_snap.append({
                                "id": a.get("id"), "n": name,
                                "p": price if a.get("flat") else price * (kids_count or 1),
                            })
                    if acts_snap:
                        snap["activities"] = acts_snap

                if kids_count:
                    snap["kids_count"] = kids_count

                if snap:
                    await database.execute(
                        "UPDATE leads SET builder_snapshot = :v WHERE lead_id = :id",
                        values={"v": json.dumps(snap), "id": lead_id},
                    )
            await database.execute(
                """
                INSERT INTO booking_change_log
                    (lead_id, field_key, field_label, change_type, old_value, new_value, changed_by, changed_at)
                VALUES
                    (:lead_id, 'order_grand_total', 'Grand Total (internal)', 'synced_from_sales', NULL, :new_v, :by, :now)
                """,
                values={"lead_id": lead_id, "new_v": str(grand), "by": who, "now": now},
            )


async def _has_decor(lead_id: int) -> bool:
    """Is decor booked on this lead? (True when unsure, so the check stays on.)"""
    try:
        d = await get_booking_detail(lead_id, settings.ADMIN_PASSWORD)
        f = next((x for sec in d.get("sections") or [] for x in sec.get("fields") or [] if x.get("field_key") == "svc_decor"), None)
        if not f or f.get("removed"):
            return False
        v = str(f.get("customer_choice") or f.get("assigned_value") or "").strip().lower()
        return v not in ("", "no", "none", "no selection", "not required", "not selected", "no decor")
    except Exception:
        logger.exception(f"Lead #{lead_id}: couldn't check decor for the packup rule")
        return True


async def _do_convert_lead(lead_id: int, who: str) -> None:
    lead_row = await database.fetch_one("SELECT status, is_booking, converted_on FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead_row:
        raise HTTPException(status_code=404, detail="Lead not found.")
    if lead_row["is_booking"]:
        raise HTTPException(status_code=400, detail="Already a confirmed booking.")
    # Restaurants have a strict packup (2026-12-05, per Shruti): packup time
    # is mandatory before a restaurant party becomes a booking.
    try:
        _pb = await database.fetch_one(
            "SELECT p.venue_type, p.packup_time, l.location_type FROM leads l "
            "LEFT JOIN lead_sales_playbook p ON p.lead_id = l.lead_id WHERE l.lead_id = :id",
            values={"id": lead_id})
        _ov = await database.fetch_one(
            "SELECT customer_choice_override FROM booking_field_overrides WHERE lead_id = :id AND field_key = 'packup_time'",
            values={"id": lead_id})
    except Exception:
        _pb, _ov = None, None
    if _pb and "restaurant" in f"{_pb['venue_type'] or ''} {_pb['location_type'] or ''}".lower() \
            and not (_pb["packup_time"] or (_ov and _ov["customer_choice_override"])) \
            and await _has_decor(lead_id):
        # 2026-12-30, per Shruti: never block — convert, and the ops sheet
        # shows the missing packup time in red (the sales page warns too).
        logger.info(f"Lead #{lead_id}: converted without a packup time (restaurant with decor)")

    now = datetime.utcnow()
    set_clauses = ["is_booking = TRUE", "status = 'New'", "non_convert_reason = NULL", "non_convert_reason_other = NULL"]
    values = {"id": lead_id}
    if not lead_row["converted_on"]:
        set_clauses.append("converted_on = :converted_on")
        values["converted_on"] = now
    # The person converting owns the booking when no Sales Lead was set
    # (2026-10-21) — so it counts on their performance page.
    set_clauses.append("event_sales_lead = COALESCE(NULLIF(TRIM(event_sales_lead), ''), :who)")
    values["who"] = who
    await database.execute(f"UPDATE leads SET {', '.join(set_clauses)} WHERE lead_id = :id", values=values)
    await _log_status_change(lead_id, lead_row["status"], "Converted to Booking", who, now)

    # 2026-09-23, per Shruti — "sync without a button. when we convert
    # sales to a booking, copy all data to admin." A sync failure must
    # never break the core conversion (the lead is already a booking at
    # this point) — logged and swallowed, not raised.
    try:
        await _copy_sales_data_to_admin_overrides(lead_id, who)
    except Exception:
        logger.exception(f"Sales-to-admin copy failed for lead #{lead_id} (booking conversion still succeeded)")
    try:
        await _copy_sales_line_quotes(lead_id, who)
    except Exception:
        logger.exception(f"Lead #{lead_id}: couldn't copy the item-wise sales quote")
    # 2026-10-21, per Shruti (Sidhant's #1106): converting from the Status
    # dropdown skipped the agreed-total sync, so the booking showed the MRP
    # total instead of the sales quote. Every conversion now locks in the
    # sales quote and sets the discount to match.
    try:
        await _lock_in_sales_quote(lead_id, who)
    except Exception:
        logger.exception(f"Lead #{lead_id}: couldn't sync the booking to the sales quote")


async def _lock_in_sales_quote(lead_id: int, who: str) -> None:
    from routers.sales_leads import _list_breakdown, _gift_bill_total
    pb = await database.fetch_one(
        "SELECT p.requirements, p.activities, l.kids_count, l.client_budget, l.client_budget_manual "
        "FROM lead_sales_playbook p JOIN leads l ON l.lead_id = p.lead_id WHERE p.lead_id = :id", values={"id": lead_id})
    if not pb:
        return
    j = lambda v: (json.loads(v) if isinstance(v, str) else v) if v is not None else None
    reqs = j(pb["requirements"]) or {}
    b = _list_breakdown(reqs, j(pb["activities"]) or [], pb["kids_count"])
    qt = float(b.get("quote_total") or 0)
    if not qt:
        return
    cb = pb["client_budget"]
    agreed = float(cb) if (pb["client_budget_manual"] and cb is not None and float(cb) < qt) else qt
    await database.execute("UPDATE leads SET client_budget = :a, client_budget_manual = TRUE WHERE lead_id = :id",
                           values={"a": agreed, "id": lead_id})
    gift_total = _gift_bill_total(reqs)
    if gift_total and gift_total > 0:
        await database.execute(
            "UPDATE leads SET gift_order_total = COALESCE(gift_order_total, :t), "
            "gift_order_status = COALESCE(gift_order_status, 'pending_stock'), "
            "gift_order_updated_by = COALESCE(gift_order_updated_by, :by), "
            "gift_order_updated_at = COALESCE(gift_order_updated_at, NOW()) WHERE lead_id = :id",
            values={"t": gift_total, "by": who, "id": lead_id})
    await _sync_discount_to_agreed_total(lead_id, who, settings.ADMIN_PASSWORD)


# ─── Line-wise sales quote on bookings (2026-10-12, per Shruti) ───────────
_SALES_KEY_TO_LINE = {"decor": "decor", "host": "host", "music": "music", "photographer": "photography",
                      "einvite_type": "einvite", "save_the_date": "save_the_date", "pinata_type": "pinata",
                      "packaging": "packaging", "return_gift_tags": "thank-you note", "pinata_bags": "piñata bags"}


async def _copy_sales_line_quotes(lead_id: int, who: str) -> None:
    """Copy the sales panel's per-item quotes onto the booking (bill_line_quotes),
    keyed like booking_pricing.line_key(). Lines the sales panel doesn't
    quote stay at their MRP."""
    from routers.sales_leads import _list_breakdown   # lazy: sales_leads imports from admin
    pb = await database.fetch_one(
        "SELECT p.requirements, p.activities, l.kids_count FROM lead_sales_playbook p JOIN leads l ON l.lead_id = p.lead_id "
        "WHERE p.lead_id = :id", values={"id": lead_id})
    if not pb:
        return
    j = lambda v: (json.loads(v) if isinstance(v, str) else v) if v is not None else None
    b = _list_breakdown(j(pb["requirements"]) or {}, j(pb["activities"]) or [], pb["kids_count"])
    out = {}
    for it in list(b["items"]) + [g for g in (b.get("gift_items") or []) if g.get("key") in ("packaging", "return_gift_tags")]:
        k = it.get("key")
        if k == "activity":
            from booking_pricing import line_key as _lk
            k = _lk("Activity: " + str((it.get("activity") or {}).get("name") or it.get("label") or ""))
            if not it.get("flat") and it.get("qty") and int(it["qty"]) != int(pb["kids_count"] or 0):
                out["kids:" + k] = int(it["qty"])
        elif k in ("music_addon", "decor_addon"):
            k = str(it.get("label") or "").strip().lower()
        else:
            k = _SALES_KEY_TO_LINE.get(k)
        if k:
            out[k] = round(out.get(k, 0.0) + float(it.get("quote") or 0), 2)
    # discounted price per return gift (2026-10-23)
    rg = (j(pb["requirements"]) or {}).get("return_gifts") or {}
    for g in (rg.get("selected_gifts") or []) if isinstance(rg, dict) else []:
        try:
            name, price = str(g["name"]), float(g.get("price"))
        except (KeyError, TypeError, ValueError):
            continue
        mrp = cat_gift_price(name)
        # price-on-request gifts (MRP 0, e.g. Live T-shirt Printing): the sales price is the price
        if mrp is not None and (price < mrp - 0.005 or (not mrp and price > 0)):
            out["giftunit:" + name.lower()] = round(price, 2)
    await update_booking_field(lead_id, FieldUpdateRequest(
        field_key="bill_line_quotes", customer_choice_override=json.dumps(out) if out else "",
        changed_by=who), settings.ADMIN_PASSWORD)


def cat_gift_price(name: str):
    from booking_pricing import GIFT_PRICES
    return GIFT_PRICES.get(name)


async def _sales_quote_for(lead_id: int) -> Optional[dict]:
    try:
        from routers.sales_leads import _list_breakdown
        pb = await database.fetch_one(
            "SELECT p.requirements, p.activities, l.kids_count, l.client_budget FROM lead_sales_playbook p "
            "JOIN leads l ON l.lead_id = p.lead_id WHERE p.lead_id = :id", values={"id": lead_id})
        if not pb:
            return None
        j = lambda v: (json.loads(v) if isinstance(v, str) else v) if v is not None else None
        b = _list_breakdown(j(pb["requirements"]) or {}, j(pb["activities"]) or [], pb["kids_count"])
        if not b["items"] and not b["gift_items"]:
            return None
        cb = float(pb["client_budget"]) if pb["client_budget"] is not None else None
        line = lambda i: {"label": i["label"], "mrp": i.get("mrp"), "quote": i.get("quote")}
        return {"items": [line(i) for i in b["items"]], "gift_items": [line(i) for i in b["gift_items"]],
                "mrp": b["total"], "quote_total": b["quote_total"], "gift_total": b["gift_total"],
                "agreed": cb if cb else b["quote_total"]}
    except Exception:
        logger.exception(f"Lead #{lead_id}: couldn't build the sales quote")
        return None


class LineQuotesRequest(BaseModel):
    quotes: Dict[str, Optional[float]] = {}
    changed_by: str


@router.post("/bookings/{lead_id}/line-quotes")
async def save_line_quotes(lead_id: int, body: LineQuotesRequest, x_admin_password: Optional[str] = Header(None)):
    """Save sales quotes for one or more items (2026-10-12, per Shruti — the
    "Sales quote" box under each service on the booking). Merged into the
    booking's bill_line_quotes; a null quote resets that item to its MRP.

    Discount = sum of the item discounts (MRP − quote) + whatever extra
    discount the user had added on top, which is kept as is. E.g. decor
    11,000 → 10,000 and spy 30,000 → 20,000 gives 14,000; if the user had
    raised it to 15,000 the extra 1,000 stays."""
    _require_admin(x_admin_password)
    who = (body.changed_by or "").strip()
    if not who:
        raise HTTPException(status_code=400, detail="changed_by is required.")
    detail = await get_booking_detail(lead_id, x_admin_password)
    pricing = detail.get("pricing")
    if not pricing:
        raise HTTPException(status_code=400, detail="This booking has no priced items yet.")
    lines = {i["key"]: i for i in pricing["items"]}
    # Packaging / thank-you note on a separate Return Gifts bill take a quote
    # too, but stay out of the event discount below (2026-10-25).
    gift_keys = {g["key"] for g in (pricing.get("gift_items") or []) if g.get("key")}

    def gap_of(items, quotes):
        return round(sum(float(i["amount"]) - float(quotes.get(i["key"], i["amount"])) for i in items), 2)

    stored = {}
    for _s in detail.get("sections") or []:
        for _f in _s.get("fields") or []:
            if _f.get("field_key") == "bill_line_quotes" and _f.get("customer_choice"):
                try:
                    stored = {k: float(v) for k, v in json.loads(_f["customer_choice"]).items()}
                except (ValueError, TypeError, AttributeError):
                    stored = {}
    old_gap = gap_of(pricing["items"], {k: v for k, v in stored.items() if k in lines})
    old_disc = float(pricing.get("discount_amt") or 0) - float(pricing.get("quote_adjustment") or 0)
    extra = round(old_disc - old_gap, 2)          # discount the user added on top of the items
    # 2026-12-02 (booking #1393, Grand Total ₹0): a discount that already
    # wiped out the whole total is a leftover mistake, not a special discount
    # — don't carry it forward. A real extra discount is never more than
    # what's left after the item quotes.
    old_mrp = round(sum(float(i["amount"]) for i in pricing["items"]), 2)
    if old_disc >= old_mrp - 0.5:
        extra = 0.0
    extra = round(min(max(0.0, extra), max(0.0, old_mrp - old_gap)), 2)
    new_q = dict(stored)
    for k, v in (body.quotes or {}).items():
        is_kids = k.startswith("kids:") and k[5:] in lines
        if k not in lines and k not in gift_keys and not is_kids:
            continue
        if v is None:
            new_q.pop(k, None)
            continue
        if v < 0:
            raise HTTPException(status_code=400, detail="A sales quote can't be negative.")
        new_q[k] = int(v) if is_kids else round(float(v), 2)
    await update_booking_field(lead_id, FieldUpdateRequest(
        field_key="bill_line_quotes", customer_choice_override=json.dumps(new_q) if new_q else "", changed_by=who), x_admin_password)
    # Kids changes move the list price, so measure the gap on fresh pricing.
    fresh = (await get_booking_detail(lead_id, x_admin_password)).get("pricing") or pricing
    total = round(gap_of(fresh["items"], new_q) + extra, 2)
    mrp = round(sum(float(i["amount"]) for i in fresh["items"]), 2)
    discount = round(min(max(0.0, total), mrp), 2)
    above = round(max(0.0, -total), 2)
    await update_booking_field(lead_id, FieldUpdateRequest(
        field_key="bill_discount_type", customer_choice_override="value", changed_by=who), x_admin_password)
    await update_booking_field(lead_id, FieldUpdateRequest(
        field_key="bill_discount_value", customer_choice_override=_num_str(discount),
        remarks=f"[{who}, {_to_ist_short_str(datetime.utcnow())}] Sum of the item discounts"
                + (f" + ₹{_num_str(extra)} extra" if extra >= 1 else ""), changed_by=who), x_admin_password)
    await update_booking_field(lead_id, FieldUpdateRequest(
        field_key="bill_quote_adjustment", customer_choice_override=_num_str(above) if above else "",
        changed_by=who), x_admin_password)
    return {"success": True, "discount": discount, "above_list": above, "extra": extra}


class GiftQuotesRequest(BaseModel):
    quotes: dict                      # {gift name: price per piece, or null = back to MRP}
    changed_by: Optional[str] = None


@router.post("/bookings/{lead_id}/gift-quotes")
async def save_gift_quotes(lead_id: int, body: GiftQuotesRequest, x_admin_password: Optional[str] = Header(None)):
    """Discounted price per return gift on a booking (2026-10-21, per Shruti).
    Stored in bill_line_quotes as "giftunit:<name>"; the Return Gift Order's
    amount to charge becomes the new gifts total."""
    _require_admin(x_admin_password)
    who = (body.changed_by or "").strip()
    if not who:
        raise HTTPException(status_code=400, detail="changed_by is required.")
    detail = await get_booking_detail(lead_id, x_admin_password)
    pricing = detail.get("pricing") or {}
    names = {g["name"].lower(): g for g in (pricing.get("gift_items") or []) if g.get("name")}
    stored = {}
    for _s in detail.get("sections") or []:
        for _f in _s.get("fields") or []:
            if _f.get("field_key") == "bill_line_quotes" and _f.get("customer_choice"):
                try:
                    stored = {k: float(v) for k, v in json.loads(_f["customer_choice"]).items()}
                except (ValueError, TypeError, AttributeError):
                    stored = {}
    for name, v in (body.quotes or {}).items():
        k = str(name).lower()
        if k not in names:
            continue
        if v is None or abs(float(v) - float(names[k]["unit"])) < 0.005:
            stored.pop("giftunit:" + k, None)
            continue
        if float(v) < 0:
            raise HTTPException(status_code=400, detail="A price can't be negative.")
        stored["giftunit:" + k] = round(float(v), 2)
    await update_booking_field(lead_id, FieldUpdateRequest(
        field_key="bill_line_quotes", customer_choice_override=json.dumps(stored) if stored else "", changed_by=who), x_admin_password)
    fresh = (await get_booking_detail(lead_id, x_admin_password)).get("pricing") or {}
    total = fresh.get("gift_total")
    if total is not None:
        await database.execute("UPDATE leads SET gift_order_total = :t, gift_order_updated_by = :w, gift_order_updated_at = :n WHERE lead_id = :id",
                               values={"t": total, "w": who, "n": datetime.utcnow(), "id": lead_id})
    return {"success": True, "gift_total": total}


async def _sync_discount_to_agreed_total(lead_id: int, who: str, x_admin_password: Optional[str]) -> Optional[float]:
    """2026-10-01, per Shruti (Prachi's booking) — "total discussed with the
    client (Rs. 60k) should reflect in the bottom sticky bar and the grand
    total, with Rs. 17500 updated in the discount value."

    The Bookings page prices a booking from CATALOGUE prices (Total MRP),
    while the sales panel quotes its own per-line costs (e.g. E-Invite ₹0 vs
    the ₹500 catalogue charge) and the rep then agrees a final figure with
    the client (leads.client_budget — "Revenue Potential" / "Total Agreed
    with Client"). Nothing tied the two together, so a converted sales
    booking showed the catalogue total instead of what the client agreed to
    pay. This sets the booking's discount to a flat ₹ amount equal to the
    gap, so Grand Total = the agreed figure exactly:
        discount = Total MRP + non-discounted fees − agreed total
    It supersedes the per-Host-tier gap discount written at conversion
    (_copy_sales_data_to_admin_overrides), since the agreed total already
    accounts for every negotiated line. Never negative: an agreed total
    above Total MRP leaves no discount (and the remark says so).
    Returns the discount written, or None if there was nothing to do."""
    lead = await database.fetch_one(
        "SELECT client_budget, is_booking FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if lead and lead["is_booking"]:
        try:
            await _copy_sales_line_quotes(lead_id, who)
        except Exception:
            logger.exception(f"Lead #{lead_id}: couldn't copy the item-wise sales quote")
    if not lead or not lead["is_booking"] or lead["client_budget"] is None:
        return None
    agreed = float(lead["client_budget"])
    if agreed <= 0:   # no real agreed figure yet — leave the discount alone (2026-12-02)
        return None
    detail = await get_booking_detail(lead_id, x_admin_password)
    pricing = detail.get("pricing")
    if not pricing:
        return None
    mrp = float(pricing["total_mrp"] or 0)
    extras = round(sum(float(x.get("amount") or 0) for x in (pricing.get("extra_items") or [])), 2)
    gap = round(mrp + extras - agreed, 2)
    discount = round(min(max(0.0, gap), mrp), 2)
    above = round(max(0.0, -gap), 2)   # quoted above the list prices (2026-10-09)
    def _inr(v):  # Indian digit grouping: 1,77,500
        n = int(round(v)); sgn = "-" if n < 0 else ""; t = str(abs(n))
        if len(t) > 3:
            head, tail = t[:-3], t[-3:]
            head = ",".join([head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1])
            t = head + "," + tail
        return sgn + t
    fees_txt = f" + ₹{_inr(extras)} fees" if extras else ""
    if gap < 0:
        note = (f"Agreed with client ₹{_inr(agreed)} is above Total MRP ₹{_inr(mrp)}{fees_txt} "
                f"— no discount; ₹{_inr(above)} added as 'Above list price' (not shown to the client).")
    else:
        note = f"Agreed with client ₹{_inr(agreed)} vs Total MRP ₹{_inr(mrp)}{fees_txt}"
    note = f"[{who}, {_to_ist_short_str(datetime.utcnow())}] {note}"
    await update_booking_field(lead_id, FieldUpdateRequest(
        field_key="bill_discount_type", customer_choice_override="value", changed_by=who), x_admin_password)
    await update_booking_field(lead_id, FieldUpdateRequest(
        field_key="bill_discount_value", customer_choice_override=_num_str(discount),
        remarks=note, changed_by=who), x_admin_password)
    await update_booking_field(lead_id, FieldUpdateRequest(
        field_key="bill_quote_adjustment", customer_choice_override=_num_str(above) if above else "",
        changed_by=who), x_admin_password)
    logger.info(f"Lead #{lead_id}: discount set to ₹{discount} so Grand Total matches agreed ₹{agreed}")
    return discount


@router.post("/bookings/{lead_id}/status")
async def update_lead_status(lead_id: int, body: StatusUpdateRequest, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)

    if not body.changed_by or not body.changed_by.strip():
        raise HTTPException(status_code=400, detail="changed_by is required.")
    who = body.changed_by.strip()

    new_status = (body.status or "").strip()

    # "Converted" never touches the leads.status column (see
    # LEAD_STATUS_DROPDOWN_VALUES above) — picking it and saving runs the
    # exact same is_booking flip as the old dedicated Convert button, so the
    # row moves to the Bookings tab and the change log records who converted it.
    if new_status == "Converted":
        await _do_convert_lead(lead_id, who)
        return {"success": True, "status": "Converted", "is_booking": True}

    if new_status not in LEAD_STATUSES:
        raise HTTPException(status_code=400, detail=f'"{new_status}" is not a valid lead status.')

    lead_row = await database.fetch_one("SELECT status, is_booking FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead_row:
        raise HTTPException(status_code=404, detail="Lead not found.")
    if lead_row["is_booking"]:
        raise HTTPException(status_code=400, detail="This is already a confirmed booking — only Cancel is available here.")
    old_status = lead_row["status"]

    new_reason = (body.non_convert_reason or "").strip()
    new_reason_other = (body.non_convert_reason_other or "").strip()
    if new_status not in NON_CONVERT_STATUSES:
        # Reason only makes sense for Not Interested / DND — clear it on any
        # other status so a stale reason doesn't linger from an earlier detour.
        new_reason, new_reason_other = "", ""
    elif new_reason and new_reason not in NON_CONVERT_REASONS:
        raise HTTPException(status_code=400, detail=f'"{new_reason}" is not a valid non-conversion reason.')

    now = datetime.utcnow()
    await database.execute(
        "UPDATE leads SET status = :status, non_convert_reason = :reason, non_convert_reason_other = :reason_other WHERE lead_id = :id",
        values={"id": lead_id, "status": new_status, "reason": new_reason or None, "reason_other": new_reason_other or None},
    )
    await _log_status_change(lead_id, old_status, new_status, who, now)
    return {"success": True, "status": new_status}


class ChangedByRequest(BaseModel):
    changed_by: str


# ─── CONVERT LEAD → BOOKING ─────────────────────────────────────────────────
# Kept as its own endpoint for any caller that wants a direct "convert" verb
# without going through the status dropdown; update_lead_status() above
# calls the same _do_convert_lead() helper when "Converted" is picked there.
@router.post("/bookings/{lead_id}/convert")
async def convert_lead_to_booking(lead_id: int, body: ChangedByRequest, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    if not body.changed_by or not body.changed_by.strip():
        raise HTTPException(status_code=400, detail="changed_by is required.")
    await _do_convert_lead(lead_id, body.changed_by.strip())
    return {"success": True, "is_booking": True}


# ─── CANCEL (booking rows only) ─────────────────────────────────────────────
# 2026-08-19, per Shruti: "give an option to cancel the event" — the only
# write action available on a confirmed booking row (see item 3/6 above).
@router.post("/bookings/{lead_id}/cancel")
async def cancel_booking(lead_id: int, body: ChangedByRequest, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    if not body.changed_by or not body.changed_by.strip():
        raise HTTPException(status_code=400, detail="changed_by is required.")
    who = body.changed_by.strip()

    lead_row = await database.fetch_one("SELECT status, is_booking FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead_row:
        raise HTTPException(status_code=404, detail="Booking not found.")
    if not lead_row["is_booking"]:
        raise HTTPException(status_code=400, detail="This is a lead, not a confirmed booking — use the status dropdown (Not Interested/DND) instead.")
    if lead_row["status"] == "Cancelled":
        raise HTTPException(status_code=400, detail="Already cancelled.")

    now = datetime.utcnow()
    await database.execute("UPDATE leads SET status = 'Cancelled' WHERE lead_id = :id", values={"id": lead_id})
    await _log_status_change(lead_id, lead_row["status"], "Cancelled", who, now)
    return {"success": True, "status": "Cancelled"}


# ─── INVOICE — SEND / RESEND ────────────────────────────────────────────────
# 2026-09-11, per Shruti: "had a manual trigger to send the update invoice
# from admin" — the original invoice already goes out automatically as an
# email attachment the moment a booking is confirmed (see routers/leads.py's
# _send_user_ack). This is the follow-up: whenever an admin has changed
# Discount % / Advance Paid / other billing fields after the fact (via the
# Billing & Rewards overrides above), this rebuilds the invoice from the
# CURRENT live-recalculated figures (the same ones get_booking_detail()
# already computes for this page) and re-sends it — reusing the same
# invoice number every time so the customer never gets two different
# numbers for one booking.
def _money(s):
    if s in (None, ""):
        return None
    try:
        return float(str(s).replace(",", "").replace("₹", "").replace("Rs.", "").strip())
    except ValueError:
        return None


@router.get("/bookings/{lead_id}/invoice.pdf")
async def preview_booking_invoice(lead_id: int, download: int = 0, x_admin_password: Optional[str] = Header(None)):
    """The invoice exactly as it would be emailed — to review in a tab or
    download first (2026-11-02, per Shruti)."""
    _require_admin(x_admin_password)
    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead_row:
        raise HTTPException(status_code=404, detail="Booking not found.")
    if not dict(lead_row).get("is_booking"):
        raise HTTPException(status_code=400, detail="This is a lead, not a confirmed booking — nothing to invoice yet.")
    _lead, _num_, pdf_bytes, filename = await _build_invoice(lead_id, x_admin_password)
    from fastapi.responses import Response
    disp = "attachment" if download else "inline"
    return Response(content=pdf_bytes, media_type="application/pdf",
                    headers={"Content-Disposition": f'{disp}; filename="{filename}"'})


@router.post("/bookings/{lead_id}/invoice/send")
async def send_booking_invoice(lead_id: int, body: ChangedByRequest, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    if not body.changed_by or not body.changed_by.strip():
        raise HTTPException(status_code=400, detail="changed_by is required.")

    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead_row:
        raise HTTPException(status_code=404, detail="Booking not found.")
    lead = dict(lead_row)
    if not lead.get("is_booking"):
        raise HTTPException(status_code=400, detail="This is a lead, not a confirmed booking — nothing to invoice yet.")
    if not lead.get("email"):
        raise HTTPException(status_code=400, detail="This booking has no email on file — nothing to send the invoice to.")
    lead, invoice_number, pdf_bytes, filename = await _build_invoice(lead_id, x_admin_password)
    who = body.changed_by.strip()
    return await _send_invoice_email(lead, lead_id, invoice_number, pdf_bytes, filename, who)


async def _build_invoice(lead_id: int, x_admin_password: Optional[str]):
    """The invoice PDF — the party plan layout with the invoice number and
    the payments actually received; no GST for now (2026-11-02, per Shruti)."""
    lead = dict(await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id}))
    invoice_number = await _get_or_create_invoice_number(lead_id)
    from booking_quote import booking_pdf
    pdf_bytes, filename = await booking_pdf(lead_id, x_admin_password, None,
                                            invoice={"number": invoice_number, "date": _fmt_date_long(date_cls.today())})
    return lead, invoice_number, pdf_bytes, filename


async def _send_invoice_email(lead, lead_id, invoice_number, pdf_bytes, filename, who):
    subject = f"📄 Your Updated Wondershop Invoice (Order #{lead_id})"
    first_name = cat.greeting_name(lead.get("parent_name")) or "there"
    body_text = (
        f"Hi {first_name},\n\n"
        f"Here's your updated invoice for booking #{lead_id} ({invoice_number}), reflecting the "
        f"current order figures.\n\n"
        f"If anything looks off, just reply to this email or WhatsApp us at +91 90044 35362.\n\n"
        f"Warmly,\nTeam Wondershop 🎈\nwondershopexperiences.com\n"
    )
    await _gmail_send(
        to_email=lead["email"], subject=subject, body=body_text,
        attachments=[(filename, pdf_bytes, "application", "pdf")],
    )
    now = datetime.utcnow()
    await database.execute("UPDATE leads SET invoice_sent_at = :now WHERE lead_id = :id", values={"now": now, "id": lead_id})
    await database.execute(
        """
        INSERT INTO booking_change_log
            (lead_id, field_key, field_label, change_type, old_value, new_value, changed_by, changed_at)
        VALUES
            (:lead_id, 'invoice', 'Invoice', 'invoice_sent', NULL, :new_v, :by, :ts)
        """,
        values={"lead_id": lead_id, "new_v": f"{invoice_number} resent to {lead['email']}", "by": who, "ts": now},
    )
    logger.info(f"Lead #{lead_id}: updated invoice ({invoice_number}) sent to {lead['email']} by {who}")
    return {"success": True, "invoice_number": invoice_number, "sent_to": lead["email"]}


# ─── RETURN GIFT ORDER (2026-10-02) ─────────────────────────────────────────
# Per Shruti: "return gifts are subject to stock availability ... we'll send a
# separate payment link after our team confirms the stock availability. ...
# show a separate section in billing ... where ops team needs to confirm the
# order, post which, we'll share a payment link with the customer on email
# and whatsapp." Gifts (+ packaging / thank-you note) are billed outside the
# event Grand Total (booking_pricing.gifts_billed_separately) and tracked
# here through a small status workflow. Columns: migrations/039.
GIFT_ORDER_STATUSES = {
    "pending_stock":   "Pending stock check",
    "stock_confirmed": "Stock confirmed",
    "link_sent":       "Payment link sent",
    "paid":            "Paid",
    "unavailable":     "Not available / cancelled",
}


def _gift_order_payload(lead: dict, snap: dict, pricing: Optional[dict]) -> Optional[dict]:
    """The Return Gift Order box on the booking page / sales panel. None when
    this booking's gifts aren't billed separately (older bookings)."""
    if not gifts_billed_separately(lead, snap):
        return None
    live_total = (pricing or {}).get("gift_total") if pricing else None
    # The amount to charge: what was billed at checkout / agreed in the sales
    # panel (or later adjusted by ops, e.g. after a partial stock shortfall)
    # — falling back to today's catalogue prices for the gifts selected.
    stored = _money_or_none(lead.get("gift_order_total"))
    total = stored if stored is not None else (live_total or None)
    if not total and not (pricing or {}).get("gift_items") and not lead.get("gift_order_status"):
        return None
    status = lead.get("gift_order_status") or "pending_stock"
    return {
        "status": status,
        "status_label": GIFT_ORDER_STATUSES.get(status, status),
        "status_options": [{"value": k, "label": v} for k, v in GIFT_ORDER_STATUSES.items()],
        "total": total,
        "catalogue_total": live_total,
        "items": (pricing or {}).get("gift_items") or [],
        "payment_link": lead.get("gift_payment_link"),
        "note": lead.get("gift_order_note"),
        "updated_by": lead.get("gift_order_updated_by"),
        "updated_at_ist": _to_ist_str(lead.get("gift_order_updated_at")) if lead.get("gift_order_updated_at") else None,
        "link_sent_at_ist": _to_ist_str(lead.get("gift_link_sent_at")) if lead.get("gift_link_sent_at") else None,
        "customer_email": lead.get("email"),
        "customer_phone": lead.get("phone"),
    }


def _money_or_none(v) -> Optional[float]:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _gift_link_message(lead: dict, total: Optional[float], link: str) -> str:
    first = cat.greeting_name(lead.get("parent_name")) or "there"
    amt = f"Rs.{total:,.0f}" if total else "the amount shown"
    return (
        f"Hi {first}, good news! The return gifts for your Wondershop booking #{lead['lead_id']} are in stock. "
        f"Please complete the payment of {amt} (100% advance) using this link: {link}\n\n"
        f"Delivery charges are extra, at actuals (paid to the delivery partner on delivery). "
        f"Reply here if you have any questions. – Team Wondershop"
    )


class GiftOrderUpdateRequest(ChangedByRequest):
    status: Optional[str] = None
    payment_link: Optional[str] = None
    note: Optional[str] = None
    # Amount to charge for the gifts (ops can adjust it, e.g. if some items
    # turn out to be unavailable). Omit to keep the current amount.
    total: Optional[float] = None
    # True = also email the payment link to the customer now (and return a
    # ready-to-send WhatsApp link for the team), moving status to link_sent.
    send_link: bool = False


@router.post("/bookings/{lead_id}/gift-order")
async def update_gift_order(lead_id: int, body: GiftOrderUpdateRequest, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    who = (body.changed_by or "").strip()
    if not who:
        raise HTTPException(status_code=400, detail="changed_by is required.")
    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead_row:
        raise HTTPException(status_code=404, detail="Booking not found.")
    lead = dict(lead_row)
    if body.status is not None and body.status not in GIFT_ORDER_STATUSES:
        raise HTTPException(status_code=400, detail="Unknown return gift order status.")

    status = body.status or lead.get("gift_order_status") or "pending_stock"
    link = (body.payment_link if body.payment_link is not None else lead.get("gift_payment_link")) or None
    link = link.strip() if link else None
    note = body.note if body.note is not None else lead.get("gift_order_note")

    if body.total is not None:
        if body.total < 0:
            raise HTTPException(status_code=400, detail="The return gifts amount can't be negative.")
        total = float(body.total)
    else:
        detail = await get_booking_detail(lead_id, x_admin_password)
        total = (detail.get("gift_order") or {}).get("total") or _money_or_none(lead.get("gift_order_total"))

    wa_link = None
    sent_to = None
    now = datetime.utcnow()
    if body.send_link:
        if not link or not re.match(r"^https?://", link):
            raise HTTPException(status_code=400, detail="Add the payment link (starting with https://) before sending it.")
        if lead.get("gift_order_status") in (None, "pending_stock") and body.status in (None, "pending_stock"):
            raise HTTPException(status_code=400, detail="Confirm stock first — set the status to Stock confirmed, then send the link.")
        msg = _gift_link_message(lead, total, link)
        if lead.get("email"):
            await _gmail_send(
                to_email=lead["email"],
                subject=f"🎁 Payment link for your return gifts (Order #{lead_id})",
                body=msg + "\n\nWarmly,\nTeam Wondershop 🎈\nwondershopexperiences.com\n",
            )
            sent_to = lead["email"]
        digits = re.sub(r"\D", "", lead.get("phone") or "")
        if digits:
            from urllib.parse import quote
            wa_link = f"https://wa.me/{digits}?text={quote(msg)}"
        status = "link_sent"

    old_status = lead.get("gift_order_status")
    await database.execute(
        """
        UPDATE leads SET gift_order_status = :status, gift_payment_link = :link, gift_order_note = :note,
               gift_order_total = COALESCE(:total, gift_order_total),
               gift_order_updated_by = :who, gift_order_updated_at = :now,
               gift_link_sent_at = CASE WHEN :sent THEN :now ELSE gift_link_sent_at END
         WHERE lead_id = :id
        """,
        values={"status": status, "link": link, "note": note, "total": total, "who": who,
                "now": now, "sent": bool(body.send_link), "id": lead_id},
    )
    change = GIFT_ORDER_STATUSES.get(status, status)
    if body.send_link:
        change += " — link emailed to " + (sent_to or "(no email on file)")
    await database.execute(
        """
        INSERT INTO booking_change_log
            (lead_id, field_key, field_label, change_type, old_value, new_value, changed_by, changed_at)
        VALUES (:lead_id, 'gift_order', 'Return Gift Order', 'field_value', :old_v, :new_v, :by, :ts)
        """,
        values={"lead_id": lead_id, "old_v": GIFT_ORDER_STATUSES.get(old_status or "", old_status),
                "new_v": change, "by": who, "ts": now},
    )
    logger.info(f"Lead #{lead_id}: return gift order -> {status} by {who}")
    return {"success": True, "status": status, "status_label": GIFT_ORDER_STATUSES.get(status, status),
            "sent_to": sent_to, "whatsapp_link": wa_link}


# ─── GOOGLE SHEET: SYNC EVERYTHING (2026-10-05, per Shruti) ──────────────────
# Rows normally update by themselves after every change (sheet_sync +
# main.py's middleware). This button-backed endpoint (re)writes every lead's
# row in one go — used once after go-live to fill the sheet, and any time to
# repair it — and removes rows for leads that no longer exist. Admin only.
@router.post("/sheet/sync-all")
async def sync_all_to_sheet(x_admin_password: Optional[str] = Header(None)):
    if _require_admin(x_admin_password) != "admin":
        raise HTTPException(status_code=403, detail="Only the admin login can do this.")
    if not settings.GOOGLE_SHEET_WEBHOOK_URL:
        raise HTTPException(status_code=503, detail="GOOGLE_SHEET_WEBHOOK_URL isn't set on the server.")
    import sheet_sync
    return await sheet_sync.sync_all()


# ─── Lead source, editable on a booking (2026-10-17, per Shruti — "Neha #11 -
# the lead source is WSR Repeat") ─────────────────────────────────────────────
class LeadSourceRequest(ChangedByRequest):
    lead_source: Optional[str] = None


@router.post("/bookings/{lead_id}/lead-source")
async def set_lead_source(lead_id: int, body: LeadSourceRequest, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    who = (body.changed_by or "").strip()
    if not who:
        raise HTTPException(status_code=400, detail="changed_by is required.")
    row = await database.fetch_one("SELECT lead_source FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not row:
        raise HTTPException(status_code=404, detail="Not found.")
    new = (body.lead_source or "").strip()[:100] or None
    if new and new not in cat.LEAD_SOURCES and new != row["lead_source"]:
        raise HTTPException(status_code=400, detail="Pick a lead source from the list.")
    if new == row["lead_source"]:
        return {"success": True, "lead_source": new}
    await database.execute("UPDATE leads SET lead_source = :v WHERE lead_id = :id", values={"v": new, "id": lead_id})
    await database.execute(
        """INSERT INTO booking_change_log (lead_id, field_key, field_label, change_type, old_value, new_value, changed_by, changed_at)
           VALUES (:id, 'lead_source', 'Lead Source', 'field_value', :o, :n, :by, :ts)""",
        values={"id": lead_id, "o": row["lead_source"], "n": new, "by": who, "ts": datetime.utcnow()})
    return {"success": True, "lead_source": new}


# ─── Sales lead, editable on a booking (2026-12-07, per Shruti) ─────────────
class SalesLeadRequest(ChangedByRequest):
    sales_lead: Optional[str] = None


@router.post("/bookings/{lead_id}/sales-lead")
async def set_sales_lead(lead_id: int, body: SalesLeadRequest, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    who = (body.changed_by or "").strip()
    if not who:
        raise HTTPException(status_code=400, detail="changed_by is required.")
    row = await database.fetch_one("SELECT event_sales_lead FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not row:
        raise HTTPException(status_code=404, detail="Not found.")
    new = (body.sales_lead or "").strip()[:100] or None
    if new == row["event_sales_lead"]:
        return {"success": True, "sales_lead": new}
    await database.execute("UPDATE leads SET event_sales_lead = :v WHERE lead_id = :id", values={"v": new, "id": lead_id})
    await database.execute(
        """INSERT INTO booking_change_log (lead_id, field_key, field_label, change_type, old_value, new_value, changed_by, changed_at)
           VALUES (:id, 'event_sales_lead', 'Sales Lead', 'field_value', :o, :n, :by, :ts)""",
        values={"id": lead_id, "o": row["event_sales_lead"], "n": new, "by": who, "ts": datetime.utcnow()})
    return {"success": True, "sales_lead": new}


# ─── TO BE CONFIRMED (2026-10-03, per Shruti) ───────────────────────────────
class TbcUpdateRequest(ChangedByRequest):
    key: str
    status: str = "confirmed"           # "confirmed" | "pending" | "removed" (custom activities only)
    price: Optional[float] = None       # confirmed price (added to Total MRP); None = no price
    note: Optional[str] = None
    unit: Optional[float] = None        # per-child price of a per-child custom activity (2026-12-03)


class CustomActivityIn(BaseModel):
    name: str
    price: Optional[float] = None       # flat price, or the per-child price when per_child
    per_child: bool = False
    changed_by: str = ""


def lead_row_kids(row) -> int:
    try:
        return max(1, int((row and row["kids_count"]) or 0))
    except (TypeError, ValueError):
        return 1


@router.post("/bookings/{lead_id}/custom-activity")
async def add_custom_activity(lead_id: int, body: CustomActivityIn, x_admin_password: Optional[str] = Header(None)):
    """Add a custom activity on the booking page (2026-12-03, per Shruti —
    same as the sales quote's custom activity). Stored like the ones copied
    over at conversion: tbc_items["custom:<name>"], priced on its row."""
    _require_admin(x_admin_password)
    who = (body.changed_by or "").strip()
    name = (body.name or "").strip()[:80]
    if not who:
        raise HTTPException(status_code=400, detail="changed_by is required.")
    if not name:
        raise HTTPException(status_code=400, detail="Type the activity name.")
    if body.price is not None and body.price < 0:
        raise HTTPException(status_code=400, detail="The price can't be negative.")
    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead_row:
        raise HTTPException(status_code=404, detail="Booking not found.")
    state = tbc_state(dict(lead_row))
    key = "custom:" + name
    if key in state and not (state[key] or {}).get("removed"):
        raise HTTPException(status_code=400, detail="That custom activity is already on this booking.")
    price = body.price
    if body.per_child and body.price is not None:
        price = round(float(body.price) * lead_row_kids(lead_row), 2)
    state[key] = {"custom": True, "name": name, "status": "pending", "price": price, "note": None,
                  "per_child": bool(body.per_child), "unit": body.price if body.per_child else None,
                  "by": who, "at": _to_ist_str(datetime.utcnow())}
    await database.execute("UPDATE leads SET tbc_items = CAST(:v AS JSONB) WHERE lead_id = :id",
                           values={"v": json.dumps(state), "id": lead_id})
    await database.execute(
        """INSERT INTO booking_change_log (lead_id, field_key, field_label, change_type, old_value, new_value, changed_by, changed_at)
           VALUES (:lead_id, 'tbc', 'Custom activity', 'field_value', NULL, :new_v, :by, :ts)""",
        values={"lead_id": lead_id, "new_v": f"Added {name}" + (f" — ₹{body.price:,.0f}" if body.price is not None else ""),
                "by": who, "ts": datetime.utcnow()})
    return {"success": True}


@router.post("/bookings/{lead_id}/tbc")
async def update_tbc_item(lead_id: int, body: TbcUpdateRequest, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    who = (body.changed_by or "").strip()
    if not who:
        raise HTTPException(status_code=400, detail="changed_by is required.")
    if body.status not in ("confirmed", "pending", "removed"):
        raise HTTPException(status_code=400, detail="Unknown status.")
    if body.price is not None and body.price < 0:
        raise HTTPException(status_code=400, detail="The price can't be negative.")
    detail = await get_booking_detail(lead_id, x_admin_password)
    if detail.get("locked"):
        raise HTTPException(status_code=400, detail="This booking is locked.")
    item = next((t for t in detail.get("to_be_confirmed") or [] if t["key"] == body.key), None)
    if not item:
        raise HTTPException(status_code=400, detail="That item is no longer on this booking.")
    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    state = tbc_state(dict(lead_row))
    now = datetime.utcnow()
    keep = {k: v for k, v in (state.get(body.key) or {}).items() if k in ("custom", "name", "photo", "per_child", "unit")}   # custom activity
    if keep.get("per_child") and body.unit is not None:   # per-child custom activity: unit × kids (2026-12-03)
        keep["unit"] = body.unit
        body.price = round(float(body.unit) * lead_row_kids(lead_row), 2)
    if body.status == "removed":
        # 2026-10-12, per Shruti — drop a custom activity (e.g. once it's in
        # the catalogue and added as a real activity). Kept, flagged removed.
        if item.get("kind") != "custom":
            raise HTTPException(status_code=400, detail="Only custom activities can be removed here.")
        state[body.key] = {**keep, "removed": True, "status": "removed", "by": who, "at": _to_ist_str(now)}
    else:
        state[body.key] = {**keep, "status": body.status, "price": body.price,
                           "note": (body.note or "").strip() or None,
                           "by": who, "at": _to_ist_str(now)}
    try:
        await database.execute(
            "UPDATE leads SET tbc_items = CAST(:v AS JSONB) WHERE lead_id = :id",
            values={"v": json.dumps(state), "id": lead_id},
        )
    except Exception as e:
        logger.exception(f"Lead #{lead_id}: couldn't save to-be-confirmed item")
        raise HTTPException(status_code=500, detail="Couldn't save — has migration 040 (tbc_items) been run?") from e
    new_v = ("Removed" if body.status == "removed" else "Confirmed" if body.status == "confirmed" else "Pending") \
        + (f" — ₹{body.price:,.0f}" if body.price is not None else "") \
        + (f" — {state[body.key]['note']}" if state[body.key].get("note") else "")
    await database.execute(
        """
        INSERT INTO booking_change_log
            (lead_id, field_key, field_label, change_type, old_value, new_value, changed_by, changed_at)
        VALUES (:lead_id, 'tbc', :label, 'field_value', :old_v, :new_v, :by, :ts)
        """,
        values={"lead_id": lead_id, "label": "To be confirmed · " + item["label"],
                "old_v": "Confirmed" if item["status"] == "confirmed" else "Pending",
                "new_v": new_v, "by": who, "ts": now},
    )
    logger.info(f"Lead #{lead_id}: TBC {body.key} -> {body.status} by {who}")
    return {"success": True}


class SendSummaryEmailRequest(ChangedByRequest):
    attach_invoice: bool = False


# ─── SUMMARY / CONFIRMATION EMAIL — RESEND ──────────────────────────────────
# 2026-09-23, per Shruti: a manual "resend the original confirmation/enquiry
# email" button from admin, for both leads and confirmed bookings alike,
# with an optional checkbox to attach the invoice PDF. The invoice is no
# longer auto-attached at booking time (see _send_user_ack in
# routers/leads.py -- an order can still change right up to the last
# minute), so this checkbox and the "Send Invoice" button above are now the
# only two ways an invoice ever goes out, both manual, once the team
# decides the booking is actually complete.
@router.post("/bookings/{lead_id}/summary/send")
async def send_summary_email(lead_id: int, body: SendSummaryEmailRequest, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    if not body.changed_by or not body.changed_by.strip():
        raise HTTPException(status_code=400, detail="changed_by is required.")

    lead_row = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead_row:
        raise HTTPException(status_code=404, detail="Booking not found.")
    lead = dict(lead_row)
    if not lead.get("email"):
        raise HTTPException(status_code=400, detail="This record has no email on file — nothing to send to.")

    # Rebuild the same LeadSubmitRequest shape /submit originally built,
    # straight off the current DB row -- LeadSubmitRequest's field names
    # mirror the leads table columns 1:1 (see _append_to_sheet's payload
    # dict for the same mapping), so a resend always reflects whatever the
    # team has since edited on the booking, not the stale original submit.
    #
    # 2026-09-23, per Shruti's "didn't get the email" report on Swati's
    # booking #3: this reconstruction is NOT the same safety net
    # send_booking_invoice() above uses (a loose SimpleNamespace) -- it's a
    # real pydantic model, so a DB row whose column types/values don't line
    # up with LeadSubmitRequest's field types (e.g. something stored where
    # a field expects a clean number) raises ValidationError here, OUTSIDE
    # of _send_user_ack's own try/except (that only wraps the send itself).
    # Uncaught, that crashed the request with a bare unhelpful 503 and no
    # server-side trace of what went wrong -- wrapping it turns that into a
    # real 502 with the actual pydantic error, so the team sees why instead
    # of a silent failure, and we can fix the specific field next time.
    try:
        snap = _parse_snapshot(lead.get("builder_snapshot"))
        req_fields = {k: lead.get(k) for k in LeadSubmitRequest.model_fields if k in lead}
        req_fields["builder_snapshot"] = snap
        fake_req = LeadSubmitRequest(**req_fields)
    except Exception as build_exc:
        logger.error(f"Lead #{lead_id}: couldn't rebuild the submission from the DB row for a summary-email resend — {build_exc}")
        raise HTTPException(
            status_code=502,
            detail=f"Couldn't rebuild this booking's data to resend the email — {build_exc}",
        )

    who = body.changed_by.strip()
    # 2026-09-23, per Shruti: "Resend Summary Email" was coming back as a
    # bare, contentless failure for EVERY booking (not just ones with odd
    # data -- confirmed on both Swati's #3 and a normal fully-formed
    # booking, #2), even after the LeadSubmitRequest-rebuild try/except
    # above. Whatever's actually failing was happening somewhere past that
    # point, fast enough that nothing ever got logged -- which is exactly
    # what an unbounded hang (Gmail/DB call that never returns, gateway
    # eventually giving up with no app-level trace at all) looks like from
    # the outside. Wrapping the rest of the endpoint two ways: a hard
    # timeout around the actual send so a hang becomes a clean, visible
    # error instead of a silent one, and a catch-all around everything
    # else so ANY exception here comes back as a real message instead of a
    # bare 503.
    try:
        reward_row = await database.fetch_one(
            "SELECT code FROM reward_codes WHERE issued_lead_id = :id ORDER BY issued_at DESC LIMIT 1", values={"id": lead_id}
        )
        referral_row = await database.fetch_one(
            "SELECT code FROM referral_codes WHERE owner_lead_id = :id ORDER BY created_at DESC LIMIT 1", values={"id": lead_id}
        )
        reward_code = reward_row["code"] if reward_row else None
        referral_code = referral_row["code"] if referral_row else None

        # 2026-09-23, per Shruti: sales can assign services (E-Invite,
        # Activities, etc.) and add remarks entirely through the admin
        # override system without ever touching builder_snapshot -- e.g.
        # Swati's booking #3, entered by sales with no builder journey at
        # all, so its snapshot has no einvite/activities in it even though
        # the admin page clearly shows "Spy x K-Pop" / "Spy Treasure Hunt"
        # as the current value for those fields. The summary email only
        # ever read builder_snapshot, so it silently dropped all of that.
        # Pull the sales panel's current values in here and fold them into
        # what _send_user_ack renders, so the email matches what's
        # actually on the admin page instead of just what came through the
        # website builder.
        overrides = await database.fetch_all(
            "SELECT field_key, field_label, customer_choice_override, assigned_value, remarks "
            "FROM booking_field_overrides WHERE lead_id = :id AND removed = FALSE",
            values={"id": lead_id},
        )
        overrides_by_key = {o["field_key"]: o for o in overrides}
        snap = dict(fake_req.builder_snapshot or {})

        act_ov = overrides_by_key.get("svc_activities")
        if not any((a or {}).get("n") for a in (snap.get("activities") or [])) and act_ov:
            act_value = (act_ov["customer_choice_override"] or act_ov["assigned_value"] or "").strip()
            if act_value:
                acts = []
                for name, _qty in _parse_csv_names(act_value):
                    match = next((a for a in cat.ACTIVITIES if a[1] == name), None)
                    acts.append({"n": name, "id": match[0] if match else None, "p": match[2] if match else None})
                if acts:
                    snap["activities"] = acts

        # Custom activities from the sales panel (2026-10-07) — on the To be
        # confirmed card, not in svc_activities; listed in the email too.
        try:
            _lr = await database.fetch_one("SELECT tbc_items FROM leads WHERE lead_id = :id", values={"id": lead_id})
            for _k, _st in tbc_state(dict(_lr) if _lr else {}).items():
                if _k.startswith("custom:") and isinstance(_st, dict) and _st.get("custom"):
                    _nm = _st.get("name") or _k[7:]
                    if not any((a or {}).get("n") == _nm for a in (snap.get("activities") or [])):
                        snap["activities"] = list(snap.get("activities") or []) + [
                            {"n": _nm, "id": None, "p": _st.get("price"),
                             "price_on_request": _st.get("price") in (None, "")}]
        except Exception:
            logger.exception(f"Lead #{lead_id}: couldn't add custom activities to the email")

        einv_ov = overrides_by_key.get("svc_einvite")
        if not (snap.get("einvite") or {}).get("n") and einv_ov:
            einv_value = (einv_ov["customer_choice_override"] or einv_ov["assigned_value"] or "").strip()
            if einv_value and einv_value != "No selection":
                match = next((i for i in cat.INVITES if i[1] == einv_value), None)
                snap["einvite"] = {"n": einv_value, "id": match[0] if match else None}

        # 2026-09-23, per Shruti — "decor is chosen in admin but is not
        # showing up in the email": same gap as activities/einvite above,
        # just for Decor. _resolve_decor_override best-effort reconstructs
        # the {"n","id","p"} shape _services_detail_list expects from the
        # override's plain display string.
        decor_ov = overrides_by_key.get("svc_decor")
        if not (snap.get("decor") or {}).get("n") and decor_ov:
            decor_value = (decor_ov["customer_choice_override"] or decor_ov["assigned_value"] or "").strip()
            decor_entry = _resolve_decor_override(decor_value)
            if decor_entry:
                snap["decor"] = decor_entry

        # Uploaded decor reference photo (2026-10-06) — shown on the Decor
        # line of the email instead of a catalogue/standard photo.
        try:
            from routers.decor_refs import current_for_lead
            _ref = await current_for_lead(lead_id)
            if _ref:
                snap["decor_ref_url"] = _ref["image_url"]
        except Exception:
            logger.exception(f"Lead #{lead_id}: couldn't attach the decor reference photo to the email")

        # 2026-10-05 — Host picked on the admin/sales side (no builder
        # journey) was missing from the email too. customer_choice_override
        # only: assigned_value on this row is the host's own NAME. With a
        # spy activity, Premium is included at no extra cost (p 0 ->
        # _services_detail_list says "included with ...").
        host_ov = overrides_by_key.get("svc_host")
        if not (snap.get("host") or {}).get("tier") and host_ov:
            host_value = (host_ov["customer_choice_override"] or "").strip()
            if host_value:
                spy_acts = [{"id": a.get("id"), "n": a.get("n")} for a in (snap.get("activities") or []) if a]
                included = host_value == cat.SPY_INCLUDED_HOST_TIER and cat.spy_host_included_by(spy_acts)
                snap["host"] = {"tier": host_value, "p": 0 if included else cat.HOST_TIER_PRICES.get(host_value)}

        # Cake (2026-10-07) — sales-module only, so never in the snapshot.
        cake_ov = overrides_by_key.get("svc_cake")
        if cake_ov and (cake_ov["customer_choice_override"] or "").strip():
            _cp = overrides_by_key.get("svc_cake_price")
            try:
                _cp = float(_cp["customer_choice_override"]) if _cp and _cp["customer_choice_override"] not in (None, "") else None
            except (TypeError, ValueError):
                _cp = None
            snap["cake"] = {"n": cake_ov["customer_choice_override"].strip(), "p": _cp}

        try:   # quoted above the list prices -> no per-line prices (2026-10-09)
            _qa = overrides_by_key.get("bill_quote_adjustment")
            _adj = float(str((_qa["customer_choice_override"] if _qa else None) or 0).replace(",", ""))
        except (TypeError, ValueError, AttributeError):
            _adj = 0.0
        if _adj > 0.5:
            snap["hide_line_prices"] = True

        act_notes_ov = overrides_by_key.get("activities_notes")
        if act_notes_ov and (act_notes_ov["customer_choice_override"] or "").strip():
            snap["activities_notes"] = act_notes_ov["customer_choice_override"].strip()

        if snap != (fake_req.builder_snapshot or {}):
            fake_req.builder_snapshot = snap

        # 2026-09-25, per Shruti (Image 5) — "put only T&C here. this field
        # is visible to the end user, so no need of the prefix ... just get
        # T&C to be put up here as is": this "Special Requests / Remarks"
        # block goes straight into the CUSTOMER-facing email, so it must
        # never carry internal admin notes (per-field remarks, "[who,
        # date] Copied from the Sales panel", Sales' own internal
        # instructions) -- only the Terms & Conditions text itself, exactly
        # as stored (terms_conditions' customer_choice_override, which is
        # the raw T&C with no prefix -- see _copy_sales_data_to_admin_
        # overrides above). This replaces the previous behaviour (2026-09-23)
        # of dumping every override's remarks plus Sales' internal notes in
        # here, which is what produced the "[Shruti, ...] Copied from the
        # Sales panel" text customers were seeing.
        tc_ov = overrides_by_key.get("terms_conditions")
        tc_value = (tc_ov["customer_choice_override"] or "").strip() if tc_ov else ""
        if tc_value:
            fake_req.remarks = tc_value

        # 2026-09-25, per Shruti — "the total in the mail and invoice is
        # not matching the Grand Total in the admin page." fake_req was
        # rebuilt straight off the leads table (see the try/except above),
        # so its billing fields (client_budget, order_grand_total, ...)
        # were whatever was last written at checkout/conversion — frozen,
        # never updated by anything done on the admin page since (Total
        # MRP is computed fresh on every admin-page load by
        # booking_pricing.compute_billing(), purely for display, with no
        # write-back to these columns). send_booking_invoice()'s PDF
        # already sidesteps this by pulling get_booking_detail()'s live
        # numbers instead of the raw DB row — do the same here so the
        # summary email (and the invoice PDF it attaches, when
        # attach_invoice is set) shows the SAME Grand Total the admin page
        # does, not a stale one.
        live_detail = await get_booking_detail(lead_id, x_admin_password)
        live_billing = {f["field_key"]: f for s in live_detail["sections"] if s["section"] == "Billing & Rewards" for f in s["fields"]}

        def _live(key):
            f = live_billing.get(key)
            return f.get("customer_choice") if f else None

        def _live_money(key):
            v = _live(key)
            if v in (None, ""):
                return None
            try:
                return float(str(v).replace(",", "").replace("₹", "").strip())
            except ValueError:
                return None

        live_pricing = live_detail.get("pricing")
        if live_pricing:
            # A quote above the list prices (2026-10-09) is folded into the
            # subtotal so the email never shows the gap as a separate figure.
            fake_req.order_grand_total = round(live_pricing["total_mrp"] + float(live_pricing.get("quote_adjustment") or 0), 2)
        fake_req.client_budget = _live_money("bill_grand_total")
        fake_req.order_discount_pct = _live_money("bill_discount_pct")
        fake_req.order_advance = _live_money("bill_advance")
        fake_req.order_balance = _live_money("bill_balance")
        fake_req.order_total_savings = _live_money("bill_total_savings")
        fake_req.order_freebies_text = _live("bill_freebies")
        # Live Return Gifts bill (2026-10-25, per Shruti — party emails show
        # the party total + advance/balance and, separately, the gifts total).
        _lp = live_pricing or {}
        _go = live_detail.get("gift_order") or {}
        fake_req.gift_bill_live = bool(_lp.get("gifts_separate") and _lp.get("gift_items"))
        if fake_req.gift_bill_live:
            fake_req.gift_order_total = _money(_go.get("total")) if _go.get("total") is not None else float(_lp.get("gift_total") or 0)
            fake_req.gift_order_status_label = _go.get("status_label")
        if lead.get("is_booking"):
            try:
                from routers.venue_info import ensure_venue_link
                fake_req.venue_info_url = await ensure_venue_link(lead_id)
            except Exception:
                logger.exception(f"Lead #{lead_id}: venue form link for the summary email failed")

        # _send_user_ack never raises on its own (by design, for the
        # original fire-and-forget /submit flow) -- it always records the
        # outcome on the lead row instead. asyncio.wait_for is the backstop
        # for the failure mode that isn't a raised exception at all: the
        # Gmail token/send calls each carry their own httpx timeout
        # (10s/15s), but if either one hangs at the connection level below
        # httpx's own timeout handling, this still bounds it instead of
        # tying up the request indefinitely.
        await asyncio.wait_for(
            _send_user_ack(lead_id, fake_req, reward_code, referral_code, attach_invoice=body.attach_invoice),
            timeout=45,
        )

        status_row = await database.fetch_one(
            "SELECT customer_email_status, customer_email_error FROM leads WHERE lead_id = :id", values={"id": lead_id}
        )
        if status_row and status_row["customer_email_status"] == "failed":
            raise HTTPException(
                status_code=502,
                detail=f"Something went wrong sending the email — {status_row['customer_email_error'] or 'unknown error'}",
            )

        now = datetime.utcnow()
        # 2026-09-23, per Shruti: the dedicated "Send Invoice" button is
        # gone from the admin UI -- this checkbox is now the only way an
        # invoice goes out, so this has to persist invoice_sent_at itself
        # (the same column the old dedicated endpoint set) or admin.html's
        # "Invoice last sent" field would silently stop updating forever.
        invoice_number = None
        if body.attach_invoice and lead.get("is_booking"):
            invoice_number = await _get_or_create_invoice_number(lead_id)
            await database.execute(
                "UPDATE leads SET invoice_sent_at = :now WHERE lead_id = :id", values={"now": now, "id": lead_id}
            )
        await database.execute(
            """
            INSERT INTO booking_change_log
                (lead_id, field_key, field_label, change_type, old_value, new_value, changed_by, changed_at)
            VALUES
                (:lead_id, 'summary_email', 'Summary Email', 'email_sent', NULL, :new_v, :by, :ts)
            """,
            values={
                "lead_id": lead_id,
                "new_v": f"resent to {lead['email']}" + (f" (with invoice {invoice_number})" if invoice_number else ""),
                "by": who, "ts": now,
            },
        )
    except HTTPException:
        raise
    except asyncio.TimeoutError:
        logger.error(f"Lead #{lead_id}: summary-email resend timed out after 45s (by {who})")
        raise HTTPException(
            status_code=502,
            detail="Sending the email took too long and timed out. It may or may not have gone out — please check the Gmail sent folder before resending again.",
        )
    except Exception as exc:
        logger.error(f"Lead #{lead_id}: summary-email resend crashed unexpectedly — {exc}")
        raise HTTPException(status_code=502, detail=f"Something unexpected went wrong resending this email — {exc}")

    logger.info(f"Lead #{lead_id}: summary email resent to {lead['email']} by {who} (attach_invoice={body.attach_invoice})")
    return {"success": True, "sent_to": lead["email"], "invoice_number": invoice_number}


# ─── EMAIL CHECK ────────────────────────────────────────────────────────────
# 2026-09-21, per Shruti: "mail didn't go for the booking that we just did".
# One button on the admin page that answers "can this server send email right
# now?" without needing the Railway logs: it checks the three GMAIL_* settings
# exist, that Google still accepts the stored refresh token, then sends a real
# test message to the team address. The reply carries Google's own reason when
# something is wrong. Nothing secret is ever returned.
@router.post("/email-check")
async def email_check(x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)

    missing = [n for n in ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN") if not getattr(settings, n, "")]
    if missing:
        return {"ok": False, "stage": "settings",
                "message": f"Not set on the server (Railway → Variables): {', '.join(missing)}."}
    try:
        await _get_gmail_access_token()
    except Exception as exc:
        return {"ok": False, "stage": "sign-in", "message": str(exc)}
    try:
        await _gmail_send(
            to_email=settings.EMAIL_TEAM,
            subject="Wondershop email check — this server can send email",
            body="This is a test message from the admin panel's email check. If you can read it, booking emails can be sent.",
        )
    except Exception as exc:
        return {"ok": False, "stage": "send", "message": str(exc)[:500]}
    return {"ok": True, "stage": "sent", "message": f"Test email sent to {settings.EMAIL_TEAM}. Check that inbox (and Spam)."}
