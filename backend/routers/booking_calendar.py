"""
Bookings on the team calendar — 2026-12-07, per Shruti.

  "by default, all events with duration (event start time and end time)
   should be clocked on contact@wondershopexperiences.com calendar"

Every confirmed booking gets one event on contact@'s own Google Calendar
(the same Google login the Slack meeting bot uses — Calendar access), from
the party start time to the end time:
  * start = the booking's Event Time; end = the sales sheet's Event End Time
    (no end time yet -> start + 3 hours, marked "end time not set").
  * title "🎉 #1395 Bianca's 7th · Powai", location = venue + Maps link,
    description = child, kids, phone, packup (strict!), link to the booking.
  * updated in place when the date / time / venue changes; removed when the
    booking is cancelled. No guests — only contact@'s calendar.
A background loop syncs every 10 minutes (only bookings whose details changed
are sent to Google); a booking edit also kicks an immediate sync.
Table booking_calendar (migration 098) remembers each booking's event id + what was sent.
"""
import asyncio
import hashlib
import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import httpx

from database import database

logger = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))
CAL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
CAL_GUESTS = ["sharma.sidhant10@gmail.com", "garg.shruti177@gmail.com"]
SITE = "https://www.wondershopexperiences.com"
DEFAULT_HOURS = 3


def _eid(lead_id: int) -> str:
    # Google event ids: letters a-v and digits only
    return f"booking{lead_id:06d}"


async def _cal(method: str, url: str, body: Optional[dict] = None) -> tuple:
    from routers.leads import _get_gmail_access_token
    tok = await _get_gmail_access_token()
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.request(method, url, json=body, headers={"Authorization": f"Bearer {tok}"})
    return r.status_code, (r.json() if r.text else {})


def _hm(v):
    from routers.event_team import _hm as h
    return h(v)


async def _event_for(lead_id: int) -> Optional[dict]:
    lead = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead:
        return None
    lead = dict(lead)
    if not lead.get("is_booking") or lead.get("status") == "Cancelled" or not lead.get("event_date"):
        return {"cancel": True}
    pb = await database.fetch_one(
        "SELECT event_end_time, packup_time, packup_strict, venue_handover_time FROM lead_sales_playbook WHERE lead_id = :id",
        values={"id": lead_id})
    pb = dict(pb) if pb else {}
    ov = {r["field_key"]: r["customer_choice_override"] for r in await database.fetch_all(
        "SELECT field_key, customer_choice_override FROM booking_field_overrides WHERE lead_id = :id "
        "AND field_key IN ('packup_time', 'packup_strict', 'venue_handover_time')", values={"id": lead_id})}
    d0 = lead["event_date"]
    sh = _hm(lead.get("event_time"))
    eh = _hm(pb.get("event_end_time"))
    if sh:
        st = datetime(d0.year, d0.month, d0.day, *sh)
        en = datetime(d0.year, d0.month, d0.day, *eh) if eh else st + timedelta(hours=DEFAULT_HOURS)
        if en <= st:
            en = st + timedelta(hours=DEFAULT_HOURS)
        when = {"start": {"dateTime": st.strftime("%Y-%m-%dT%H:%M:00"), "timeZone": "Asia/Kolkata"},
                "end": {"dateTime": en.strftime("%Y-%m-%dT%H:%M:00"), "timeZone": "Asia/Kolkata"}}
    else:   # no time yet: an all-day event so the date is still blocked
        when = {"start": {"date": d0.isoformat()}, "end": {"date": (d0 + timedelta(days=1)).isoformat()}}
    child = (str(lead.get("child_names") or "").split(",")[0] or "").strip()
    age = (str(lead.get("child_ages") or "").split(",")[0] or "").strip()
    venue = (lead.get("venue") or "").strip()
    maps = (lead.get("venue_maps_link") or "").strip()
    try:
        from event_naming import area_of
        area = area_of(venue, lead.get("city"))
    except Exception:
        area = ""
    try:
        n = int(float(age))
        age_txt = f"{n}{'th' if 11 <= n % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"
    except (TypeError, ValueError):
        age_txt = ""
    title = f"🎉 #{lead_id} " + (f"{child.split(' ')[0].title()}'s {age_txt}".strip() if child else "Party") + (f" · {area}" if area else "")
    packup = ov.get("packup_time") or pb.get("packup_time")
    strict = str(ov.get("packup_strict") or pb.get("packup_strict") or "").strip().lower() in ("yes", "true", "1")
    handover = ov.get("venue_handover_time") or pb.get("venue_handover_time")
    desc = "\n".join(x for x in [
        f"Wondershop party #{lead_id}",
        f"Child: {child}" + (f" ({age})" if age else "") if child else "",
        f"Parent: {lead.get('parent_name') or ''} {lead.get('phone') or ''}".strip(),
        f"Kids: {lead['kids_count']}" if lead.get("kids_count") else "",
        f"Theme: {lead['theme']}" if lead.get("theme") else "",
        f"Venue handover: {handover}" if handover else "",
        (f"⚠️ STRICT packup: {packup}" if strict else f"Packup: {packup}") if packup else "",
        "" if eh else f"(End time not set on the booking — shown as {DEFAULT_HOURS} hours)" if sh else "(Party time not set yet)",
        f"Sales lead: {lead['event_sales_lead']}" if lead.get("event_sales_lead") else "",
        f"Map: {maps}" if maps else "",
        f"Booking: {SITE}/admin.html#booking-{lead_id}",
    ] if x)
    return {"summary": title, "location": venue + (f" — {maps}" if maps and venue else maps), "description": desc,
            "status": "confirmed", "transparency": "opaque",
            "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 24 * 60}]},
            # 2027-01-02, per Shruti: every confirmed party on Sid's and Shruti's
            # calendars — as guests, with no invite emails (sendUpdates=none)
            "attendees": [{"email": e} for e in CAL_GUESTS], "guestsCanModify": False,
            **when}


async def sync_one(lead_id: int) -> str:
    ev = await _event_for(lead_id)
    row = await database.fetch_one("SELECT sig FROM booking_calendar WHERE lead_id = :id", values={"id": lead_id})
    if ev is None or ev.get("cancel"):
        if row and row["sig"] != "cancelled":
            code, _ = await _cal("DELETE", f"{CAL}/{_eid(lead_id)}?sendUpdates=none")
            if code not in (200, 204, 404, 410):
                raise RuntimeError(f"Calendar delete failed ({code})")
            await database.execute("UPDATE booking_calendar SET sig = 'cancelled', synced_at = NOW() WHERE lead_id = :id",
                                   values={"id": lead_id})
            return "removed"
        return "skip"
    sig = hashlib.sha1(json.dumps(ev, sort_keys=True).encode()).hexdigest()[:20]
    if row and row["sig"] == sig:
        return "same"
    code, body = await _cal("PUT", f"{CAL}/{_eid(lead_id)}?sendUpdates=none", ev)
    if code == 404:
        code, body = await _cal("POST", f"{CAL}?sendUpdates=none", dict(ev, id=_eid(lead_id)))
    if code in (401, 403):
        raise PermissionError("The Google login on Railway needs Calendar access (run get_gmail_token.py again).")
    if code >= 300:
        raise RuntimeError(f"Calendar error {code}: {str(body)[:200]}")
    await database.execute(
        """INSERT INTO booking_calendar (lead_id, event_id, sig, synced_at) VALUES (:id, :e, :s, NOW())
           ON CONFLICT (lead_id) DO UPDATE SET event_id = EXCLUDED.event_id, sig = EXCLUDED.sig, synced_at = NOW()""",
        values={"id": lead_id, "e": _eid(lead_id), "s": sig})
    return "updated" if row else "created"


def kick(lead_id: int) -> None:
    async def _go():
        try:
            await sync_one(lead_id)
        except Exception as exc:
            logger.warning(f"Lead #{lead_id}: calendar sync failed: {exc}")
    try:
        asyncio.get_running_loop().create_task(_go())
    except Exception:
        pass


async def sync_all() -> dict:
    today = datetime.now(IST).date()
    rows = await database.fetch_all(
        """SELECT l.lead_id FROM leads l LEFT JOIN booking_calendar c ON c.lead_id = l.lead_id
           WHERE (l.is_booking = TRUE AND l.event_date >= :d) OR (c.lead_id IS NOT NULL AND c.sig <> 'cancelled')
           ORDER BY l.event_date""", values={"d": today - timedelta(days=1)})
    out = {}
    for r in rows:
        try:
            res = await sync_one(r["lead_id"])
            if res not in ("same", "skip"):
                out[r["lead_id"]] = res
        except PermissionError as exc:
            logger.warning(str(exc))
            return {"error": str(exc)}
        except Exception as exc:
            logger.warning(f"Lead #{r['lead_id']}: calendar sync failed: {exc}")
    if out:
        logger.info(f"Booking calendar sync: {out}")
    return out


async def scheduler():
    await asyncio.sleep(60)
    while True:
        try:
            await sync_all()
        except Exception as exc:
            logger.warning(f"Booking calendar loop failed: {exc}")
        await asyncio.sleep(600)
