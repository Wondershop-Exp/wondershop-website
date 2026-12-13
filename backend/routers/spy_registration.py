"""
Spy Agent i-card registration — one page per Spy-theme booking.

Architecture (2026-09-22, per Shruti follow-up — "This form will be
unique to a party. How will I trigger the form for every party? ...
I'll suggest give an option for bookings with spy on it to upload the
invite and then generate this page."):

- spy_registration_pages (migration 034) holds one row per BOOKING that
  has this turned on: lead_id, a random share_token (same trust model as
  packaging_lists.share_token — the long token IS the access control, no
  login for parents), and the uploaded invite image, stored as BYTEA in
  Postgres (same pattern as vendor_master.cancelled_cheque_file) and
  served back by GET /invite-image/{token} below — no external image
  host to manage.

- Admin (admin.html, gated by the existing X-Admin-Password) uploads an
  invite for any Spy-theme booking via POST /admin/{lead_id}/invite.
  That single call is the trigger Shruti asked for: it creates the
  spy_registration_pages row + share_token the FIRST time it's called
  for a booking, and just replaces the image (keeping the same link)
  every time after. GET /admin/{lead_id} tells admin.html whether one
  already exists, so it can show "Replace Invite" + the live link vs.
  a first-time "Upload Invite" prompt.

- The public page (spy-agent-registration.html?t=<share_token>) calls
  GET /party/{token} to get the child's name / mission label / invite
  image URL / event date & venue — all derived server-side from the
  `leads` row via the token, never supplied by the browser — and POSTs
  to /register with just that token; the sheet's tab name (mission_label)
  is looked up server-side too, which closes the old gap where event_id
  was free text the browser could send unvalidated.

Submissions are relayed to their OWN dedicated Google Apps Script webhook
(SPY_SHEET_WEBHOOK_URL — deliberately separate from GOOGLE_SHEET_WEBHOOK_URL,
which stays scoped to the Leads & Bookings sheet) with
action="spy_agent_registration" — see spy_sheet_webhook.js's
_appendSpyRegistration(), which creates (or reuses) one worksheet tab per
party inside that dedicated sheet, and (if a photo was uploaded) saves it
to a Drive folder and puts a link to it in the row, since a Sheet cell
can't hold an image directly.
"""
import base64
import json
import logging
import re
import secrets
from datetime import datetime
from typing import Optional

import httpx
from fastapi import APIRouter, Form, File, Header, UploadFile, HTTPException, Response
from pydantic import BaseModel

from database import database
from config import settings
from routers.admin import _require_admin, _to_ist_str

router = APIRouter()
logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 5 * 1024 * 1024  # 5MB — comfortably fits a phone photo
ALLOWED_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp"}
_EXT_BY_TYPE = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


def _sniff_file_type(raw: bytes) -> Optional[str]:
    """What the file REALLY is, judged from its first bytes — the browser-
    supplied Content-Type is just a claim and can say anything (same check
    as vendor_onboarding.py's, image-only subset)."""
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _clean(v: Optional[str]) -> str:
    return (v or "").strip()


def _format_date(d) -> str:
    if not d:
        return ""
    try:
        return d.strftime("%d %B %Y")
    except AttributeError:
        return str(d)


def _format_time(t: Optional[str]) -> str:
    """'16:00' -> '4:00 PM'. Falls back to whatever was stored if it isn't
    HH:MM (free text has crept into this field before)."""
    t = (t or "").strip()
    if not t:
        return ""
    try:
        hh, mm = (int(x) for x in t.split(":")[:2])
        suffix = "AM" if hh < 12 else "PM"
        hh12 = hh % 12 or 12
        return f"{hh12}:{mm:02d} {suffix}"
    except (ValueError, TypeError):
        return t


def _clean_time(v: Optional[str]) -> Optional[str]:
    """Validates + normalises a 'HH:MM' 24h time string, same convention
    as leads.event_time. Blank/None -> None (nothing on file). Anything
    else that doesn't parse raises a 400 rather than silently storing
    garbage, since these times feed a parent-facing display."""
    v = (v or "").strip()
    if not v:
        return None
    try:
        hh, mm = (int(x) for x in v.split(":")[:2])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError
        return f"{hh:02d}:{mm:02d}"
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Time must be in HH:MM 24-hour format.")


def _mission_label(lead) -> str:
    """Used both as the public page's title and as the worksheet tab name
    in the dedicated Spy sheet. Deliberately just child name + event date
    — always available and accurate, unlike an invented ordinal/quest
    name that would need typing in by hand somewhere."""
    child = _clean(lead.get("child_names")) or "Guest"
    date_str = _format_date(lead.get("event_date"))
    return f"{child} — {date_str}" if date_str else child


def _ordinal(n_str: Optional[str]) -> str:
    """'10' -> '10th'. child_ages/child_genders are comma-joined per-child
    (builder.html supports multiple kids on one booking) — the public
    Spy mission page is framed around a single agent, so this and
    _pronoun() below both just take the first child (2026-09-23, per
    Shruti — restoring the "On Her 10th Birthday Quest" style line the
    old hardcoded page had, now driven by the booking's real data instead
    of a value someone had to type in by hand per party)."""
    first = (n_str or "").split(",")[0].strip()
    if not first.isdigit():
        return ""
    n = int(first)
    if 10 <= n % 100 <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


_BOY_WORDS = {"boy", "b", "male", "m", "son", "his", "him", "he"}
_GIRL_WORDS = {"girl", "g", "female", "f", "daughter", "her", "she"}


def _gender(genders_str: Optional[str]) -> str:
    """'Boy' / 'Girl' / '' from whatever form the booking stores gender in.
    2026-10-29, per Shruti ("change their to her/him based on the gender")
    -- builder.html saves "Boy"/"Girl" but Slack leads save "Male"/"Female"
    (slack_leads.py) and old imports use lowercase, so anything other than
    an exact "boy"/"girl" used to fall through to "their"."""
    first = (genders_str or "").split(",")[0].strip().lower().rstrip(".")
    if first in _BOY_WORDS:
        return "Boy"
    if first in _GIRL_WORDS:
        return "Girl"
    return ""


def _pronoun(genders_str: Optional[str]) -> str:
    g = _gender(genders_str)
    return "his" if g == "Boy" else "her" if g == "Girl" else "their"


_HP_WORDS = ("harry", "potter", "hogwarts", "wizard")


async def _theme_kind(lead_id: int, lead_theme: Optional[str]) -> str:
    """'hp' for Harry Potter parties, else 'spy' (2026-12-13, per Shruti --
    "for all harry potter themes, please change the language from spy to
    harry potter terminology"). Reads the booking's Theme as admin last set
    it (booking_field_overrides) and falls back to leads.theme."""
    texts = [lead_theme or ""]
    try:
        o = await database.fetch_one(
            """SELECT customer_choice_override, assigned_value FROM booking_field_overrides
               WHERE lead_id = :id AND field_key = 'theme' AND NOT removed""", values={"id": lead_id})
        if o:
            texts = [o["customer_choice_override"] or "", o["assigned_value"] or ""] + texts
    except Exception:
        pass
    for t in texts:
        low = t.strip().lower()
        if not low:
            continue
        return "hp" if (low == "hp" or any(w in low for w in _HP_WORDS)) else "spy"
    return "spy"


async def _ensure_page(lead_id: int) -> str:
    """Return this booking's share_token, creating its registration page row
    (with no invite) the first time. 404 if the booking doesn't exist."""
    existing = await database.fetch_one(
        "SELECT share_token FROM spy_registration_pages WHERE lead_id = :lead_id",
        values={"lead_id": lead_id},
    )
    if existing:
        return existing["share_token"]
    lead = await database.fetch_one("SELECT lead_id FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead:
        raise HTTPException(status_code=404, detail="No booking found with that lead ID.")
    token = secrets.token_urlsafe(18)
    await database.execute(
        "INSERT INTO spy_registration_pages (lead_id, share_token) VALUES (:lead_id, :token)",
        values={"lead_id": lead_id, "token": token},
    )
    return token


# ─── ADMIN: upload/replace the invite, check current status ───────────────
# Mirrors admin.html's existing X-Admin-Password pattern (see
# routers/admin.py's _require_admin, reused here rather than duplicated).


async def _suggested_pickup_time(lead_id: int):
    """2026-09-25, per Shruti — "prefill if the data is present in the
    sales panel. same goes for website bookings. if the data was input
    earlier by the client - prefill it for website bookings also."

    Looks for a pick-up time the admin hasn't typed into
    spy_registration_pages yet, in two possible places (mutually
    exclusive per booking — a lead is either sales- or website-origin):
      - Sales panel: lead_sales_playbook.requirements.einvite_details.pickup_time
      - Website/builder: leads.builder_snapshot.einvite.pickup_time
    Returns (value, source_label) or (None, None) if neither has one.
    This is only ever a SUGGESTION shown in the admin UI — it is never
    auto-saved into spy_registration_pages; the admin still has to hit
    Save for it to stick.
    """
    def _j(v):
        if not v:
            return None
        return json.loads(v) if isinstance(v, str) else v

    pb = await database.fetch_one(
        "SELECT requirements FROM lead_sales_playbook WHERE lead_id = :id",
        values={"id": lead_id},
    )
    if pb:
        req = _j(pb["requirements"]) or {}
        details = req.get("einvite_details")
        if isinstance(details, dict) and details.get("pickup_time"):
            return details["pickup_time"], "Sales panel"

    lead = await database.fetch_one(
        "SELECT builder_snapshot FROM leads WHERE lead_id = :id",
        values={"id": lead_id},
    )
    if lead:
        snap = _j(lead["builder_snapshot"]) or {}
        einvite = snap.get("einvite")
        if isinstance(einvite, dict) and einvite.get("pickup_time"):
            return einvite["pickup_time"], "Website booking"

    return None, None


async def _gender_info(lead_id: int, override: Optional[str]) -> dict:
    lead = await database.fetch_one("SELECT child_genders FROM leads WHERE lead_id = :id", values={"id": lead_id})
    booking_gender = _gender(lead["child_genders"]) if lead else ""
    effective = _gender(override) or booking_gender
    return {
        "booking_gender": booking_gender,
        "child_gender_override": _gender(override),
        "child_pronoun": "his" if effective == "Boy" else "her" if effective == "Girl" else "their",
    }


async def _host_token(lead_id: int) -> str:
    """The private token for the host's "who has registered" page
    (2026-11-17). Created the first time it's needed, so every page row --
    however it was created -- gets one without touching each INSERT."""
    row = await database.fetch_one(
        "SELECT host_token FROM spy_registration_pages WHERE lead_id = :id", values={"id": lead_id})
    if row and row["host_token"]:
        return row["host_token"]
    token = secrets.token_urlsafe(18)
    await database.execute(
        "UPDATE spy_registration_pages SET host_token = :t WHERE lead_id = :id AND host_token IS NULL",
        values={"t": token, "id": lead_id})
    row = await database.fetch_one(
        "SELECT host_token FROM spy_registration_pages WHERE lead_id = :id", values={"id": lead_id})
    return row["host_token"] if row else token


@router.get("/admin/{lead_id}")
async def admin_get_status(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    row = await database.fetch_one(
        """SELECT share_token, (invite_image IS NOT NULL) AS has_invite,
                  invite_image_name, updated_on,
                  drop_off_time, pick_up_time, show_pickup_drop,
                  pickup_drop_source, pickup_drop_updated_at,
                  tshirt_size_enabled, tshirt_size_options,
                  (tshirt_chart_image IS NOT NULL) AS has_tshirt_chart,
                  tshirt_chart_image_name, child_gender_override
           FROM spy_registration_pages WHERE lead_id = :lead_id""",
        values={"lead_id": lead_id},
    )
    if not row:
        suggested_val, suggested_src = await _suggested_pickup_time(lead_id)
        return {
            "exists": False, "show_pickup_drop": True, "tshirt_size_enabled": False,
            "pick_up_time_suggested": suggested_val,
            "pick_up_time_suggested_source": suggested_src,
            **(await _gender_info(lead_id, None)),
        }
    suggested_val, suggested_src = (None, None)
    if not row["pick_up_time"]:
        suggested_val, suggested_src = await _suggested_pickup_time(lead_id)
    return {
        "exists": True,
        "share_token": row["share_token"],
        "share_url": f"/spy-agent-registration.html?t={row['share_token']}",
        "has_invite": bool(row["has_invite"]),
        "invite_image_name": row["invite_image_name"],
        "drop_off_time": row["drop_off_time"],
        "pick_up_time": row["pick_up_time"],
        "pick_up_time_suggested": suggested_val,
        "pick_up_time_suggested_source": suggested_src,
        "show_pickup_drop": row["show_pickup_drop"] if row["show_pickup_drop"] is not None else True,
        "pickup_drop_source": row["pickup_drop_source"],
        "pickup_drop_updated_at": _to_ist_str(row["pickup_drop_updated_at"]),
        # 2026-09-23, per Shruti — optional per-event T-Shirt Size question
        # (see migration 037). tshirt_size_options is stored as the admin's
        # own comma-separated text verbatim (not split here) since
        # admin.html just needs to redisplay it in the same textbox.
        "tshirt_size_enabled": bool(row["tshirt_size_enabled"]),
        "tshirt_size_options": row["tshirt_size_options"] or "",
        "has_tshirt_chart": bool(row["has_tshirt_chart"]),
        "tshirt_chart_image_name": row["tshirt_chart_image_name"],
        **(await _gender_info(lead_id, row["child_gender_override"])),
        "host_url": f"/spy-registrations.html?h={await _host_token(lead_id)}",
    }


@router.post("/admin/{lead_id}/generate")
async def admin_generate_link(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    """2026-10-29, per Shruti -- "for some events, we might not have an
    invite, so let us generate a link without invite upload as well. this
    is an admin feature." Creates the page with no invite; the public page
    already falls back to its coded invite card. An invite can still be
    uploaded later -- the link stays the same."""
    _require_admin(x_admin_password)
    token = await _ensure_page(lead_id)
    return {"success": True, "share_token": token, "share_url": f"/spy-agent-registration.html?t={token}"}


class GenderUpdate(BaseModel):
    gender: Optional[str] = None   # "Boy" / "Girl" / "" (= use the booking's gender)


@router.post("/admin/{lead_id}/gender")
async def admin_set_gender(lead_id: int, body: GenderUpdate, x_admin_password: Optional[str] = Header(None)):
    """Boy/Girl for the "On Her/His 8th Birthday Quest" line, for bookings
    with no gender on file (or a wrong one). Blank clears the override."""
    _require_admin(x_admin_password)
    token = await _ensure_page(lead_id)
    g = _gender(body.gender) or None
    await database.execute(
        "UPDATE spy_registration_pages SET child_gender_override = :g WHERE lead_id = :lead_id",
        values={"g": g, "lead_id": lead_id},
    )
    return {"success": True, "share_token": token, "share_url": f"/spy-agent-registration.html?t={token}",
            **(await _gender_info(lead_id, g))}


@router.post("/admin/{lead_id}/invite")
async def admin_upload_invite(
    lead_id: int,
    invite_image: UploadFile = File(...),
    x_admin_password: Optional[str] = Header(None),
):
    _require_admin(x_admin_password)

    lead = await database.fetch_one("SELECT lead_id FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead:
        raise HTTPException(status_code=404, detail="No booking found with that lead ID.")

    raw = await invite_image.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise HTTPException(status_code=400, detail="That image is too large — please keep it under 5MB.")
    if not raw:
        raise HTTPException(status_code=400, detail="No image was received — please choose a file and try again.")
    sniffed = _sniff_file_type(raw)
    if sniffed is None:
        raise HTTPException(status_code=400, detail="The invite must be a JPG, PNG, or WEBP image.")

    existing = await database.fetch_one(
        "SELECT share_token FROM spy_registration_pages WHERE lead_id = :lead_id",
        values={"lead_id": lead_id},
    )
    if existing:
        token = existing["share_token"]
        await database.execute(
            """UPDATE spy_registration_pages
               SET invite_image = :img, invite_image_name = :name, invite_image_type = :type
               WHERE lead_id = :lead_id""",
            values={"img": raw, "name": invite_image.filename, "type": sniffed, "lead_id": lead_id},
        )
    else:
        token = secrets.token_urlsafe(18)
        await database.execute(
            """INSERT INTO spy_registration_pages (lead_id, share_token, invite_image, invite_image_name, invite_image_type)
               VALUES (:lead_id, :token, :img, :name, :type)""",
            values={"lead_id": lead_id, "token": token, "img": raw, "name": invite_image.filename, "type": sniffed},
        )

    return {
        "success": True,
        "share_token": token,
        "share_url": f"/spy-agent-registration.html?t={token}",
    }


class TshirtSizeUpdate(BaseModel):
    enabled: bool = False
    options: Optional[str] = None   # comma-separated, admin-typed verbatim


@router.post("/admin/{lead_id}/tshirt-size")
async def admin_set_tshirt_size(lead_id: int, body: TshirtSizeUpdate, x_admin_password: Optional[str] = Header(None)):
    """Turns the T-Shirt Size question on/off for this booking's
    registration page and saves the admin-typed list of size options
    (2026-09-23, per Shruti — see migration 037's comment). Creates the
    spy_registration_pages row (same first-call-creates-it pattern as
    admin_upload_invite/admin_set_pickup_drop above) if this booking
    doesn't have one yet — so turning this on is itself a valid way to
    generate the registration link for a booking that has no invite image."""
    _require_admin(x_admin_password)
    lead = await database.fetch_one("SELECT lead_id FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead:
        raise HTTPException(status_code=404, detail="No booking found with that lead ID.")

    options = (body.options or "").strip() or None
    existing = await database.fetch_one(
        "SELECT share_token FROM spy_registration_pages WHERE lead_id = :lead_id",
        values={"lead_id": lead_id},
    )
    if existing:
        token = existing["share_token"]
        await database.execute(
            """UPDATE spy_registration_pages
               SET tshirt_size_enabled = :enabled, tshirt_size_options = :options
               WHERE lead_id = :lead_id""",
            values={"enabled": body.enabled, "options": options, "lead_id": lead_id},
        )
    else:
        token = secrets.token_urlsafe(18)
        await database.execute(
            """INSERT INTO spy_registration_pages (lead_id, share_token, tshirt_size_enabled, tshirt_size_options)
               VALUES (:lead_id, :token, :enabled, :options)""",
            values={"lead_id": lead_id, "token": token, "enabled": body.enabled, "options": options},
        )
    return {
        "success": True,
        "share_token": token,
        "share_url": f"/spy-agent-registration.html?t={token}",
        "tshirt_size_enabled": body.enabled,
        "tshirt_size_options": options or "",
    }


@router.post("/admin/{lead_id}/tshirt-chart")
async def admin_upload_tshirt_chart(
    lead_id: int,
    chart_image: UploadFile = File(...),
    x_admin_password: Optional[str] = Header(None),
):
    """Uploads/replaces the size chart image for this booking's T-Shirt
    Size question — same validation + storage pattern as
    admin_upload_invite() above (BYTEA in Postgres, sniffed rather than
    trusting the browser's Content-Type). Re-uploaded fresh per event
    since the chart itself can change (2026-09-23, per Shruti)."""
    _require_admin(x_admin_password)

    lead = await database.fetch_one("SELECT lead_id FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead:
        raise HTTPException(status_code=404, detail="No booking found with that lead ID.")

    raw = await chart_image.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise HTTPException(status_code=400, detail="That image is too large — please keep it under 5MB.")
    if not raw:
        raise HTTPException(status_code=400, detail="No image was received — please choose a file and try again.")
    sniffed = _sniff_file_type(raw)
    if sniffed is None:
        raise HTTPException(status_code=400, detail="The size chart must be a JPG, PNG, or WEBP image.")

    existing = await database.fetch_one(
        "SELECT share_token FROM spy_registration_pages WHERE lead_id = :lead_id",
        values={"lead_id": lead_id},
    )
    if existing:
        token = existing["share_token"]
        await database.execute(
            """UPDATE spy_registration_pages
               SET tshirt_chart_image = :img, tshirt_chart_image_name = :name, tshirt_chart_image_type = :type
               WHERE lead_id = :lead_id""",
            values={"img": raw, "name": chart_image.filename, "type": sniffed, "lead_id": lead_id},
        )
    else:
        token = secrets.token_urlsafe(18)
        await database.execute(
            """INSERT INTO spy_registration_pages (lead_id, share_token, tshirt_chart_image, tshirt_chart_image_name, tshirt_chart_image_type)
               VALUES (:lead_id, :token, :img, :name, :type)""",
            values={"lead_id": lead_id, "token": token, "img": raw, "name": chart_image.filename, "type": sniffed},
        )

    return {
        "success": True,
        "share_token": token,
        "share_url": f"/spy-agent-registration.html?t={token}",
        "tshirt_chart_image_name": chart_image.filename,
    }


class PickupDropUpdate(BaseModel):
    drop_off_time: Optional[str] = None   # 'HH:MM' 24h, or '' / None to clear
    pick_up_time: Optional[str] = None
    show_pickup_drop: bool = True


@router.post("/admin/{lead_id}/pickup-drop")
async def admin_set_pickup_drop(
    lead_id: int,
    body: PickupDropUpdate,
    x_admin_password: Optional[str] = Header(None),
):
    """Admin sets (or clears) the official drop-off/pick-up time for a
    party, and whether to show that block on the public registration page
    at all. Creates the spy_registration_pages row if this booking hasn't
    had an invite uploaded yet -- admin shouldn't have to upload an invite
    first just to set pickup/drop times."""
    _require_admin(x_admin_password)

    lead = await database.fetch_one("SELECT lead_id FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead:
        raise HTTPException(status_code=404, detail="No booking found with that lead ID.")

    drop_off = _clean_time(body.drop_off_time)
    pick_up = _clean_time(body.pick_up_time)
    now = datetime.utcnow()

    existing = await database.fetch_one(
        "SELECT share_token FROM spy_registration_pages WHERE lead_id = :lead_id",
        values={"lead_id": lead_id},
    )
    if existing:
        token = existing["share_token"]
        await database.execute(
            """UPDATE spy_registration_pages
               SET drop_off_time = :drop_off, pick_up_time = :pick_up,
                   show_pickup_drop = :show, pickup_drop_source = 'admin',
                   pickup_drop_updated_at = :now
               WHERE lead_id = :lead_id""",
            values={"drop_off": drop_off, "pick_up": pick_up, "show": body.show_pickup_drop, "now": now, "lead_id": lead_id},
        )
    else:
        token = secrets.token_urlsafe(18)
        await database.execute(
            """INSERT INTO spy_registration_pages
                   (lead_id, share_token, drop_off_time, pick_up_time, show_pickup_drop,
                    pickup_drop_source, pickup_drop_updated_at)
               VALUES (:lead_id, :token, :drop_off, :pick_up, :show, 'admin', :now)""",
            values={
                "lead_id": lead_id, "token": token, "drop_off": drop_off, "pick_up": pick_up,
                "show": body.show_pickup_drop, "now": now,
            },
        )

    return {
        "success": True,
        "share_token": token,
        "share_url": f"/spy-agent-registration.html?t={token}",
        "drop_off_time": drop_off,
        "pick_up_time": pick_up,
        "show_pickup_drop": body.show_pickup_drop,
    }


# ─── PUBLIC: party info, invite image, and the registration form itself ───

@router.get("/party/{token}")
async def get_party_info(token: str):
    row = await database.fetch_one(
        """SELECT (srp.invite_image IS NOT NULL) AS has_invite,
                  srp.drop_off_time, srp.pick_up_time, srp.show_pickup_drop,
                  srp.tshirt_size_enabled, srp.tshirt_size_options,
                  (srp.tshirt_chart_image IS NOT NULL) AS has_tshirt_chart,
                  srp.child_gender_override,
                  srp.lead_id, l.theme,
                  l.child_names, l.child_ages, l.child_genders,
                  l.event_date, l.event_time, l.venue,
                  l.venue_contact_name, l.venue_contact_phone
           FROM spy_registration_pages srp
           JOIN leads l ON l.lead_id = srp.lead_id
           WHERE srp.share_token = :token""",
        values={"token": token},
    )
    if not row:
        raise HTTPException(status_code=404, detail="This registration link isn't valid — please check the link your host shared.")
    # 2026-09-23, per Shruti ("link is not working") — databases' Record
    # type (backend/routers/admin.py already works around this the same
    # way, via dict(lead_row)) is a Sequence, not a Mapping, so it has no
    # .get() — every .get() call below was raising AttributeError and
    # turning into a 500/503 on every single request, which is why this
    # endpoint (never actually exercised until the frontend was wired up
    # to call it) silently never worked. Bracket access (row["x"]) already
    # worked fine elsewhere in this file; converting to a plain dict here
    # makes .get() (with its "or default" fallback pattern) safe too.
    row = dict(row)

    return {
        "child_name": _clean(row.get("child_names")) or "Agent",
        "theme_kind": await _theme_kind(row["lead_id"], row.get("theme")),
        "mission_label": _mission_label(row),
        # 2026-09-23, per Shruti — "on her 10th birthday quest" style
        # phrasing, restored from the booking's own real data (age/gender)
        # rather than a value someone had to hand-type per party. Blank
        # when the age isn't on file — the frontend falls back to a
        # generic "on their birthday quest" line in that case.
        "age_ordinal": _ordinal(row.get("child_ages")),
        # Admin's Boy/Girl override (spy panel) wins over the booking's gender.
        "child_pronoun": _pronoun(row.get("child_gender_override") or row.get("child_genders")),
        "event_date_display": _format_date(row.get("event_date")),
        "event_time_display": _format_time(row.get("event_time")),
        "venue": _clean(row.get("venue")),
        "contact_name": _clean(row.get("venue_contact_name")),
        "contact_phone": _clean(row.get("venue_contact_phone")),
        "has_invite": bool(row.get("has_invite")),
        "invite_image_url": f"/api/spy-registration/invite-image/{token}" if row.get("has_invite") else None,
        # 2026-09-23, per Shruti — drop-off/pick-up times, shown only if
        # admin hasn't hidden the block; when admin hasn't set them yet,
        # the page itself asks the parent to confirm what they were told
        # (see /confirm-pickup-drop below), which becomes the official
        # time -- needs_confirmation covers "neither set" as well as
        # "only one of the two set" so the prompt always collects both.
        "show_pickup_drop": row.get("show_pickup_drop") if row.get("show_pickup_drop") is not None else True,
        # Raw 'HH:MM' alongside the display string so the frontend can
        # prefill an <input type="time"> in the confirm prompt when only
        # ONE of the two is set -- _display alone (e.g. "4:00 PM") can't
        # be fed back into a time input.
        "drop_off_time": row.get("drop_off_time"),
        "pick_up_time": row.get("pick_up_time"),
        "drop_off_time_display": _format_time(row.get("drop_off_time")) or None,
        "pick_up_time_display": _format_time(row.get("pick_up_time")) or None,
        "pickup_drop_needs_confirmation": not (row.get("drop_off_time") and row.get("pick_up_time")),
        # 2026-09-23, per Shruti — optional per-event T-Shirt Size question
        # (see migration 037). Options are admin-typed as one comma-
        # separated string; split/trimmed/filtered here so the frontend
        # gets a plain list to build the dropdown from.
        "tshirt_size_enabled": bool(row.get("tshirt_size_enabled")),
        "tshirt_size_options": [
            s.strip() for s in (row.get("tshirt_size_options") or "").split(",") if s.strip()
        ],
        "tshirt_chart_image_url": f"/api/spy-registration/tshirt-chart-image/{token}" if row.get("has_tshirt_chart") else None,
    }


@router.get("/invite-image/{token}")
async def get_invite_image(token: str):
    row = await database.fetch_one(
        "SELECT invite_image, invite_image_type FROM spy_registration_pages WHERE share_token = :token",
        values={"token": token},
    )
    if not row or not row["invite_image"]:
        raise HTTPException(status_code=404, detail="No invite image uploaded yet.")
    return Response(content=bytes(row["invite_image"]), media_type=row["invite_image_type"] or "image/jpeg")


@router.get("/tshirt-chart-image/{token}")
async def get_tshirt_chart_image(token: str):
    row = await database.fetch_one(
        "SELECT tshirt_chart_image, tshirt_chart_image_type FROM spy_registration_pages WHERE share_token = :token",
        values={"token": token},
    )
    if not row or not row["tshirt_chart_image"]:
        raise HTTPException(status_code=404, detail="No size chart uploaded yet.")
    return Response(content=bytes(row["tshirt_chart_image"]), media_type=row["tshirt_chart_image_type"] or "image/jpeg")


@router.post("/register")
async def register_spy_agent(
    token: str = Form(...),
    agent_name: str = Form(...),
    agent_dob: str = Form(""),   # optional since 2026-10-29, per Shruti
    parent_name: str = Form(""),   # optional since 2026-10-29, per Shruti
    parent_phone: str = Form(""),
    # 2026-09-23, per Shruti — "add a checkbox asking parents to receive
    # information for birthdays, latest theme launches and discounts."
    # Sent by spy-agent-registration.html as the literal string 'true'/
    # 'false' (always present — see that page's submit handler), not a
    # real HTML form checkbox post (which omits the field entirely when
    # unchecked), so it's read as a string and compared rather than typed
    # as bool.
    marketing_opt_in: str = Form("false"),
    # 2026-09-23, per Shruti — optional per-event T-Shirt Size question.
    # Not declared as a hard-required Form field because it's only
    # required when THIS booking turned the question on (validated below,
    # once the booking's own tshirt_size_enabled is known) — a booking
    # that never turned it on must keep accepting submissions with no
    # tshirt_size at all.
    tshirt_size: Optional[str] = Form(None),
    agent_photo: Optional[UploadFile] = File(None),
):
    token = _clean(token)
    agent_name = _clean(agent_name)
    agent_dob = _clean(agent_dob)
    parent_name = _clean(parent_name)
    parent_phone = _clean(parent_phone)
    tshirt_size = _clean(tshirt_size)

    if not token:
        raise HTTPException(status_code=400, detail="Missing registration link reference — please use the link exactly as shared.")
    if not agent_name:
        raise HTTPException(status_code=400, detail="Agent Name is required.")

    row = await database.fetch_one(
        """SELECT l.child_names, l.event_date, srp.tshirt_size_enabled FROM spy_registration_pages srp
           JOIN leads l ON l.lead_id = srp.lead_id
           WHERE srp.share_token = :token""",
        values={"token": token},
    )
    if not row:
        raise HTTPException(status_code=404, detail="This registration link isn't valid — please check the link your host shared.")
    # See get_party_info's comment above — _mission_label() calls .get() on
    # this row, which the raw databases Record doesn't support.
    mission_label = _mission_label(dict(row))

    if row["tshirt_size_enabled"] and not tshirt_size:
        raise HTTPException(status_code=400, detail="T-Shirt Size is required.")

    photo_b64 = None
    photo_filename = None
    if agent_photo is not None and agent_photo.filename:
        # Read at most one byte past the limit so an oversized upload is
        # refused without ever being loaded into memory in full.
        raw = await agent_photo.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            raise HTTPException(status_code=400, detail="That photo is too large — please keep it under 5MB.")
        if raw:
            sniffed = _sniff_file_type(raw)
            if sniffed is None:
                raise HTTPException(status_code=400, detail="The agent photo must be a JPG, PNG, or WEBP image.")
            photo_b64 = base64.b64encode(raw).decode("ascii")
            photo_filename = f"{agent_name or 'agent'}.{_EXT_BY_TYPE[sniffed]}"

    if not settings.SPY_SHEET_WEBHOOK_URL:
        logger.warning("SPY_SHEET_WEBHOOK_URL not set — spy agent registration not saved anywhere")
        raise HTTPException(status_code=503, detail="Registration isn't accepting submissions right now — please try again later.")

    payload = {
        "action": "spy_agent_registration",
        "event_id": token,
        "mission_label": mission_label,
        "submitted_at": datetime.utcnow().isoformat(),
        "agent_name": agent_name,
        "agent_dob": agent_dob,
        "parent_name": parent_name,
        "parent_phone": parent_phone,
        "marketing_opt_in": marketing_opt_in.strip().lower() == "true",
        "tshirt_size": tshirt_size or "",
        "agent_photo_b64": photo_b64 or "",
        "agent_photo_filename": photo_filename or "",
    }
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            r = await client.post(settings.SPY_SHEET_WEBHOOK_URL, json=payload)
        logger.info(f"Spy agent registration ({token}, {agent_name}): sheet append -> {r.status_code}")
        ok = False
        try:
            ok = bool(r.json().get("success"))
        except Exception:
            pass
        if not ok:
            logger.error(f"Spy agent registration ({token}, {agent_name}): sheet reported failure — {r.text[:500]}")
            raise HTTPException(status_code=502, detail="Something went wrong saving the registration — please try again.")
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Spy agent registration ({token}, {agent_name}): sheet append failed — {exc}")
        raise HTTPException(status_code=502, detail="Something went wrong saving the registration — please try again.")

    return {"success": True}


def _drive_file_id(url: str) -> str:
    m = re.search(r"/d/([A-Za-z0-9_-]{10,})", url or "") or re.search(r"[?&]id=([A-Za-z0-9_-]{10,})", url or "")
    return m.group(1) if m else ""


@router.get("/host/{host_token}")
async def get_host_registrations(host_token: str):
    """2026-11-17, per Shruti -- "a lot of parents keep asking about
    registrations, can we give them a link to see the registrations, only
    for their party. don't show additional columns like dob, marketing
    communication answer, tshirt size (if not applicable)".

    Registrations live only in the dedicated Spy Google Sheet (one tab per
    party), so this asks that sheet's Apps Script for this party's tab
    (action="list_spy_registrations", see spy_sheet_webhook.js) and returns
    ONLY: agent name, parent name, photo, registered time (no parent phone
    either -- 2026-11-19, per Shruti),
    and T-shirt size when this party asks for it. DOB and the marketing
    answer never leave the backend."""
    host_token = _clean(host_token)
    row = await database.fetch_one(
        """SELECT srp.share_token, srp.tshirt_size_enabled, srp.lead_id, l.theme,
                  l.child_names, l.event_date, l.event_time, l.venue
           FROM spy_registration_pages srp
           JOIN leads l ON l.lead_id = srp.lead_id
           WHERE srp.host_token = :t""",
        values={"t": host_token},
    )
    if not host_token or not row:
        raise HTTPException(status_code=404, detail="This link isn't valid — please check the link your host team shared.")
    row = dict(row)
    show_tshirt = bool(row.get("tshirt_size_enabled"))

    if not settings.SPY_SHEET_WEBHOOK_URL:
        raise HTTPException(status_code=503, detail="Registrations can't be loaded right now — please try again later.")
    try:
        async with httpx.AsyncClient(timeout=25, follow_redirects=True) as client:
            r = await client.post(settings.SPY_SHEET_WEBHOOK_URL, json={
                "action": "list_spy_registrations",
                "event_id": row["share_token"],
                "mission_label": _mission_label(row),
            })
        data = r.json()
    except Exception as exc:
        logger.error(f"Spy host view ({host_token}): sheet read failed — {exc}")
        raise HTTPException(status_code=502, detail="Registrations can't be loaded right now — please try again in a minute.")
    if not data.get("success"):
        logger.error(f"Spy host view ({host_token}): sheet reported failure — {str(data)[:300]}")
        raise HTTPException(status_code=502, detail="Registrations can't be loaded right now — please try again in a minute.")

    out = []
    for rec in data.get("rows") or []:
        name = _clean(str(rec.get("Agent Name") or ""))
        if not name:
            continue
        photo = _clean(str(rec.get("Agent Photo") or ""))
        fid = _drive_file_id(photo)
        item = {
            "agent_name": name,
            "parent_name": _clean(str(rec.get("Parent Name") or "")),
            "registered_at": _clean(str(rec.get("Timestamp") or "")),
            "photo_url": photo if photo.startswith("http") else "",
            "photo_thumb": f"https://drive.google.com/thumbnail?id={fid}&sz=w200" if fid else "",
        }
        if show_tshirt:
            item["tshirt_size"] = _clean(str(rec.get("T-Shirt Size") or ""))
        out.append(item)

    return {
        "child_name": _clean(row.get("child_names")) or "the birthday child",
        "event_date_display": _format_date(row.get("event_date")),
        "event_time_display": _format_time(row.get("event_time")),
        "venue": _clean(row.get("venue")),
        "show_tshirt": show_tshirt,
        "theme_kind": await _theme_kind(row["lead_id"], row.get("theme")),
        "registrations": out,
    }


class ConfirmPickupDropRequest(BaseModel):
    token: str
    drop_off_time: str
    pick_up_time: str


@router.post("/confirm-pickup-drop")
async def confirm_pickup_drop(body: ConfirmPickupDropRequest):
    """A parent confirming the drop-off/pick-up time on the public page,
    shown whenever admin hasn't set one yet (get_party_info's
    pickup_drop_needs_confirmation). Their answer BECOMES the official
    time (2026-09-23, per Shruti — "ask the user to confirm the actual
    drop and pickup time and update admin") and is logged to
    booking_change_log so admin.html's Modification Trail shows it came
    from the parent, not the team."""
    token = _clean(body.token)
    if not token:
        raise HTTPException(status_code=400, detail="Missing registration link reference — please use the link exactly as shared.")
    drop_off = _clean_time(body.drop_off_time)
    pick_up = _clean_time(body.pick_up_time)
    if not drop_off or not pick_up:
        raise HTTPException(status_code=400, detail="Please provide both the drop-off and pick-up time.")

    row = await database.fetch_one(
        "SELECT lead_id, drop_off_time, pick_up_time FROM spy_registration_pages WHERE share_token = :token",
        values={"token": token},
    )
    if not row:
        raise HTTPException(status_code=404, detail="This registration link isn't valid — please check the link your host shared.")

    now = datetime.utcnow()
    await database.execute(
        """UPDATE spy_registration_pages
           SET drop_off_time = :drop_off, pick_up_time = :pick_up,
               pickup_drop_source = 'parent', pickup_drop_updated_at = :now
           WHERE share_token = :token""",
        values={"drop_off": drop_off, "pick_up": pick_up, "now": now, "token": token},
    )

    old_display = (
        f"Drop off {_format_time(row['drop_off_time'])} / Pick up {_format_time(row['pick_up_time'])}"
        if row["drop_off_time"] or row["pick_up_time"] else None
    )
    await database.execute(
        """INSERT INTO booking_change_log
               (lead_id, field_key, field_label, change_type, old_value, new_value, changed_by, changed_at)
           VALUES (:lead_id, 'spy_pickup_drop', 'Drop-off / Pick-up Time', 'confirmed_by_parent', :old_v, :new_v, 'Parent (registration page)', :now)""",
        values={
            "lead_id": row["lead_id"],
            "old_v": old_display,
            "new_v": f"Drop off {_format_time(drop_off)} / Pick up {_format_time(pick_up)}",
            "now": now,
        },
    )

    logger.info(f"Spy pickup/drop confirmed by parent for lead #{row['lead_id']} ({token}): drop {drop_off}, pickup {pick_up}")
    return {
        "success": True,
        "drop_off_time_display": _format_time(drop_off),
        "pick_up_time_display": _format_time(pick_up),
    }
