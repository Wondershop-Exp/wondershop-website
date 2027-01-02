"""
Partners & Expenses per booking — 2026-10-12, per Shruti.

"one activity can have many volunteers ... for spy, we have 4-8 stations,
every station can have 1-2 volunteers - shall we track the volunteers for
every event? ... we can also add payment", then (same day): "we don't need
to distinguish between vendor and volunteer. Let everyone be a partner ...
The new section should cover everything - decor, music, volunteers, cake,
activities/engagement, mascot, etc. ... Basically any cost for an event that
we want to link to this event should come up here - including transport,
printing or any other additional cost ... rename person to partner ... would
like to track all expenses in this section against the event" (replacing the
team's expense sheet: supplier, bill amount, date, paid in, tag, remarks).

One row per cost: partner (from the partners list, or any name — "Porter",
"Petrol"), category (Host / Volunteer / Decor / Transport / Printing ...,
open-ended), details (activity, station, what it was for), bill date, amount,
and how it was paid (Pending / Gpay / Cash / ...). Saved as a whole list.

ADMIN ONLY — payouts are hidden from the sales team: these endpoints are not
in security.SALES_ALLOWED (the sales password gets a 403 before reaching
them) and admin.html doesn't render the section for the sales login.

Table event_team (migration 049).
  GET  /api/admin/event-team/{lead_id}
  POST /api/admin/event-team/{lead_id}   {rows:[...], changed_by}
Host rows also name the host(s) on the feedback form (routers/feedback.py).
"""
import json
import logging
import re
from datetime import date, datetime
from typing import List, Optional

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from database import database
from routers.admin import _require_admin, _to_ist_str

logger = logging.getLogger(__name__)
router = APIRouter()

# Suggestions only — any other category can be typed in.
CATEGORIES = ["Host", "Volunteer", "Lead volunteer", "Activity", "Decor", "Music", "Cake", "Mascot",
              "Photographer", "Social media", "Return gifts", "Printing", "Transport", "Food",
              "Materials", "Other"]
PAID_VIA = ["Pending", "Gpay", "Cash", "Bank transfer", "UPI (other)", "Card"]


def _num(v):
    try:
        return None if v in (None, "") else round(float(v), 2)
    except (TypeError, ValueError):
        return None


def _date(v) -> Optional[date]:
    if not v:
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="Bill date must be a date (YYYY-MM-DD).")


async def team_rows(lead_id: int) -> list:
    try:
        rows = await database.fetch_all(
            "SELECT * FROM event_team WHERE lead_id = :id ORDER BY sort_order, id", values={"id": lead_id})
    except Exception:
        logger.exception("event_team read failed (run migration 049?)")
        return []
    out = []
    for r in rows:
        r = dict(r)
        out.append({
            "id": r["id"], "partner": r["person_name"], "category": r["role"], "details": r["assigned_to"],
            "bill_date": r["bill_date"].isoformat() if r.get("bill_date") else None,
            "amount": float(r["amount"]) if r["amount"] is not None else None,
            "paid_via": r.get("paid_via") or ("Paid" if r["paid"] else "Pending"),
            "paid": bool(r["paid"]), "paid_at": _to_ist_str(r["paid_at"]),
        })
    return out


async def host_names(lead_id: int) -> Optional[str]:
    names = [r["partner"] for r in await team_rows(lead_id) if (r["category"] or "").strip().lower() == "host"]
    names = list(dict.fromkeys(n.strip() for n in names if n and n.strip()))
    if not names:
        return None
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " & " + names[-1]


def _summary(rows: list) -> dict:
    total = sum(r["amount"] or 0 for r in rows)
    paid = sum(r["amount"] or 0 for r in rows if r["paid"])
    return {"rows": len(rows), "total": round(total, 2), "paid": round(paid, 2), "pending": round(total - paid, 2)}


@router.get("/admin/event-team/{lead_id}")
async def get_team(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    if _require_admin(x_admin_password) != "admin":
        raise HTTPException(status_code=403, detail="Partners & Expenses is for admins only.")
    rows = await team_rows(lead_id)
    return {"rows": rows, "categories": CATEGORIES, "paid_via": PAID_VIA, "summary": _summary(rows)}


class TeamRow(BaseModel):
    partner: Optional[str] = None
    category: Optional[str] = None
    details: Optional[str] = None
    bill_date: Optional[str] = None
    amount: Optional[float] = None
    paid_via: Optional[str] = None


class TeamSave(BaseModel):
    rows: List[TeamRow] = []
    changed_by: str = ""


@router.post("/admin/event-team/{lead_id}")
async def save_team(lead_id: int, body: TeamSave, x_admin_password: Optional[str] = Header(None)):
    if _require_admin(x_admin_password) != "admin":
        raise HTTPException(status_code=403, detail="Partners & Expenses is for admins only.")
    who = (body.changed_by or "").strip()
    if not who:
        raise HTTPException(status_code=400, detail="changed_by is required.")
    if not await database.fetch_one("SELECT lead_id FROM leads WHERE lead_id = :id", values={"id": lead_id}):
        raise HTTPException(status_code=404, detail="Booking not found.")
    # Original "paid on" times, kept while a row stays paid.
    old_paid = {}
    for r in await database.fetch_all(
            "SELECT person_name, role, assigned_to, paid_at FROM event_team WHERE lead_id = :id AND paid",
            values={"id": lead_id}):
        old_paid[(r["person_name"], r["role"], r["assigned_to"])] = r["paid_at"]
    clean = []
    for r in body.rows:
        name = (r.partner or "").strip()
        if not name and r.amount in (None, 0):
            continue   # empty row
        if not name:
            raise HTTPException(status_code=400, detail="Every row with an amount needs a partner / payee name.")
        if r.amount is not None and r.amount < 0:
            raise HTTPException(status_code=400, detail=f"Amount can't be negative ({name}).")
        clean.append(r)
    now = datetime.utcnow()
    # Who was already on the team (Host / Volunteer), so only people newly
    # added get a calendar invite (2026-11-29, per Shruti).
    _old_people = {((r["person_name"] or "").strip().lower(), (r["role"] or "").strip().lower())
                   for r in await database.fetch_all("SELECT person_name, role FROM event_team WHERE lead_id = :id", values={"id": lead_id})}
    async with database.transaction():
        await database.execute("DELETE FROM event_team WHERE lead_id = :id", values={"id": lead_id})
        for i, r in enumerate(clean):
            name = (r.partner or "").strip()[:120]
            cat = (r.category or "").strip()[:40] or None
            det = (r.details or "").strip()[:300] or None
            via = (r.paid_via or "").strip()[:30] or "Pending"
            paid = via.lower() != "pending"
            paid_at = (old_paid.get((name, cat, det)) or now) if paid else None
            await database.execute(
                """INSERT INTO event_team (lead_id, sort_order, person_name, role, assigned_to, bill_date, amount,
                                           paid_via, paid, paid_at, updated_by, updated_at)
                   VALUES (:lid, :i, :n, :cat, :det, :bd, :a, :via, :p, :pa, :by, :now)""",
                values={"lid": lead_id, "i": i, "n": name, "cat": cat, "det": det, "bd": _date(r.bill_date),
                        "a": _num(r.amount), "via": via, "p": paid, "pa": paid_at, "by": who[:80], "now": now})
    logger.info(f"Lead #{lead_id}: partners & expenses saved ({len(clean)} rows) by {who}")
    new_people = []
    for r in clean:
        nm, cat = (r.partner or "").strip(), (r.category or "").strip()
        if cat.lower() in INVITE_ROLES and (nm.lower(), cat.lower()) not in _old_people and \
                (nm, cat) not in [(a, b) for a, b, _ in new_people]:
            new_people.append((nm, cat, (r.details or "").strip()))
    out = await get_team(lead_id, x_admin_password)
    out["invites"] = await send_invites(lead_id, new_people) if new_people else {"sent": [], "no_email": [], "failed": []}
    return out


# ─── calendar invites (2026-11-29, per Shruti) ─────────────────────────────
# "whenever we update a host or a volunteer against a party, send a calendar
# invite to that person to block their date and time" — then: "create an
# event and add them as participants ... they'll be directly invited", "if
# the venue maps is updated, add that to the location", "same for
# decorator, wherever the email is available".
#
# Sent as a real calendar invitation (iMIP: a text/calendar; method=REQUEST
# part in the email), which Gmail / Google Calendar, Apple Mail and Outlook
# show as an invite with Yes / No and put straight on the person's calendar
# — no file to open. Each person has a stable event id per party, so when
# the date, time, venue or Maps link changes the same event is updated
# (refresh_invites) instead of a second one being created.
# Email comes from the partner list (vendor_master: name or contact name).
# Time: venue handover → pack-up when known, else event time + 4 hours (IST).
INVITE_ROLES = {"host", "volunteer", "lead volunteer", "decor", "decorator"}


def _hm(v):
    """'15:30' / '3:30 PM' / '3 PM' / '3:30PM' -> (15, 30), else None."""
    import re
    m = re.match(r"^\s*(\d{1,2})(?:[:.](\d{2}))?\s*([AaPp])?", str(v or ""))
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").upper()
    if ap == "P" and h < 12:
        h += 12
    if ap == "A" and h == 12:
        h = 0
    return (h, mi) if h < 24 and mi < 60 else None


async def _volunteer_info(lead_id: int) -> dict:
    """Reporting time + event coordinator typed in the volunteer strip of the
    decorator job card (2026-12-04, per Shruti)."""
    try:
        r = await database.fetch_one("SELECT data FROM decor_job_cards WHERE lead_id = :id", values={"id": lead_id})
        d = r and r["data"]
        d = json.loads(d) if isinstance(d, str) else (d or {})
        return {"report": (d.get("vol_report") or "").strip(), "coord": (d.get("vol_lead") or "").strip(),
                "coord_phone": (d.get("vol_lead_phone") or "").strip()}
    except Exception:
        return {"report": "", "coord": "", "coord_phone": ""}


def _ics_esc(t):
    return str(t or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _slug(t):
    import re
    return re.sub(r"[^a-z0-9]+", "-", str(t or "").lower()).strip("-")[:40] or "x"


async def _party_info(lead_id: int):
    from datetime import timedelta
    lead = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not lead or not lead["event_date"]:
        return None
    lead = dict(lead)
    pb = None
    try:
        pb = await database.fetch_one("SELECT venue_handover_time, packup_time FROM lead_sales_playbook WHERE lead_id = :id",
                                      values={"id": lead_id})
    except Exception:
        pass
    ov = {}
    try:   # times edited on the booking page win over the sales sheet's
        ov = {r["field_key"]: r["customer_choice_override"] for r in await database.fetch_all(
            "SELECT field_key, customer_choice_override FROM booking_field_overrides WHERE lead_id = :id "
            "AND field_key IN ('venue_handover_time', 'packup_time')", values={"id": lead_id})}
    except Exception:
        pass
    vol = await _volunteer_info(lead_id)
    d0 = lead["event_date"]
    # Team reports at the reporting time when set, else 1 hour before the party
    # starts (2026-12-09, per Shruti — #1436 Sunny got 12 PM, the decorator's
    # venue handover, for a 3:30 PM party). Handover only if there's no party time.
    ev = _hm(lead.get("event_time"))
    ho = _hm(ov.get("venue_handover_time") or (pb and pb["venue_handover_time"]))
    ev_dt = datetime(d0.year, d0.month, d0.day, *ev) if ev else None
    ho_dt = datetime(d0.year, d0.month, d0.day, *ho) if ho else None
    rep_dt = datetime(d0.year, d0.month, d0.day, *_hm(vol["report"])) if _hm(vol["report"]) else None
    is_spy = False
    try:
        is_spy = bool(await database.fetch_one("SELECT 1 FROM spy_clue_jobs WHERE lead_id = :id LIMIT 1", values={"id": lead_id})) \
            or "spy" in str(lead.get("theme") or "").lower()
    except Exception:
        is_spy = "spy" in str(lead.get("theme") or "").lower()
    if rep_dt:
        st = rep_dt
    elif ev_dt:
        st = ev_dt - timedelta(hours=1)
    else:
        st = ho_dt or datetime(d0.year, d0.month, d0.day, 10, 0)
    endhm = _hm(ov.get("packup_time") or (pb and pb["packup_time"]))
    en = datetime(d0.year, d0.month, d0.day, *endhm) if endhm else st + timedelta(hours=4)
    if en <= st:
        en = st + timedelta(hours=4)
    child = (str(lead.get("child_names") or "").split(",")[0] or "").strip()
    venue = (lead.get("venue") or "").strip()
    maps = (lead.get("venue_maps_link") or "").strip()
    return {"lead": lead, "st": st, "en": en, "child": child, "venue": venue, "maps": maps,
            "ev_dt": ev_dt, "ho_dt": ho_dt, "rep_dt": rep_dt, "is_spy": is_spy,
            "report": vol["report"], "coord": vol["coord"], "coord_phone": vol["coord_phone"],
            "title": _heading(venue, lead.get("city"), st),
            "cancelled": lead.get("status") == "Cancelled"}


def _heading(venue, city, st) -> str:
    """'Event Confirmed: Mahim | Sat, 5th Dec 3:30PM' — area, date and the
    time the team reports (2026-12-04, per Shruti)."""
    try:
        from event_naming import area_of
        area = area_of(venue, city)
    except Exception:
        area = ""
    n = st.day
    suf = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    h12 = st.hour % 12 or 12
    tm = f"{h12}{(':%02d' % st.minute) if st.minute else ''}{'AM' if st.hour < 12 else 'PM'}"
    when = f"{st.strftime('%a')}, {n}{suf} {st.strftime('%b')} {tm}"
    return "Event Confirmed: " + (f"{area} | " if area else "") + when


async def _email_for(name: str) -> str:
    v = await database.fetch_one(
        "SELECT email FROM vendor_master WHERE (LOWER(TRIM(name)) = LOWER(:n) OR LOWER(TRIM(primary_contact_name)) = LOWER(:n)) "
        "AND COALESCE(TRIM(email), '') <> '' ORDER BY is_active DESC LIMIT 1", values={"n": name.strip()})
    return (v and v["email"] or "").strip()


TEAM_INBOX = "contact@wondershopexperiences.com"   # always on the invite (2026-11-29, per Shruti)
# 2026-12-22, per Shruti — "stop calendar invites for our members, it's
# confusing them": only these get party calendar invites now (hosts,
# volunteers, decorators get none; they still get the T-1 email etc.).
INVITE_ONLY = [TEAM_INBOX, "mitikasangoi@gmail.com", "sharma.sidhant10@gmail.com", "garg.shruti177@gmail.com"]


async def _team_people(lead_id: int) -> list:
    """Everyone on the party who gets the invite: (name, role, details, email)."""
    out, seen = [], set()
    for r in await team_rows(lead_id):
        nm, cat = (r["partner"] or "").strip(), (r["category"] or "").strip()
        if not nm or cat.lower() not in INVITE_ROLES:
            continue
        key = (nm.lower(), cat.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append((nm, cat, (r["details"] or "").strip(), await _email_for(nm)))
    return out


def minutes_before(role: str, details: str = "", is_spy: bool = False) -> int:
    """When each person must REACH, before the party (2027-01-01, per Shruti —
    one time only): host 60 · volunteers 90 · decorator 180 (the venue
    handover caps it) · DJ / artists (tattoo, face painting, glitter, hair) 30 ·
    bubble artist 30 before the bubble show on the schedule (ops sheet)."""
    r, d = (role or "").lower(), (details or "").lower()
    if r.startswith("decor"):
        return 180
    if r == "host" or r.startswith("host"):
        return 60
    if "volunteer" in r:
        return 90
    return 30


def show_time_from_schedule(schedule: str, words=("bubble",)):
    """The time on the event schedule line naming the show (e.g. "17:00\tBubble show"), as (h, m)."""
    for line in (schedule or "").splitlines():
        if any(w in line.lower() for w in words):
            t = _hm(line)
            if t:
                return t
    return None


def info_spy_volunteer(r: str, is_spy: bool) -> bool:
    return bool(is_spy and "volunteer" in r)


async def _send_party_invite(lead_id: int, info: dict, team: list, to: list, update: bool = False):
    """ONE calendar event per party (2026-11-29, per Shruti — "1 single invite
    to everyone"): every host / volunteer / decorator with an email plus the
    team inbox are attendees of the same event; `to` is who gets this email."""
    import base64, re, time
    from datetime import timedelta
    from email.message import EmailMessage
    import httpx
    from config import settings
    from routers.leads import _get_gmail_access_token
    st, en, venue, maps = info["st"], info["en"], info["venue"], info["maps"]
    fmt = lambda x: x.strftime("%Y%m%dT%H%M%S")
    org = settings.EMAIL_FROM or TEAM_INBOX
    location = venue + (f" — {maps}" if maps and venue else maps)
    roster = None   # filled below, with each person's reach-by time
    coord = (info.get("coord") or "") + (f" · {info['coord_phone']}" if info.get("coord_phone") else "")
    report = info.get("report") or ""

    def desc_for(with_roster, duty="", reach=None):
        return (f"Wondershop party #{lead_id}.\n" + (f"Your duty: {duty}\n" if duty else "")
                + (f"Please reach by: {reach.strftime('%I:%M %p').lstrip('0')}\n" if reach else "")
                + (f"Venue: {venue}\n" if venue else "") + (f"Map: {maps}\n" if maps else "")
                + (f"Event Coordinator: {coord}\n" if coord else "")
                + (f"\nTeam:\n{roster}\n" if (roster and with_roster) else "") + "\nPlease keep this time free. Questions? +91 90044 35362")
    method = "CANCEL" if info.get("cancelled") else "REQUEST"
    attendees = [("Wondershop Experiences" if e == TEAM_INBOX else e.split("@")[0], e) for e in INVITE_ONLY]
    seq = int(time.time()) - 1790000000

    def att_lines_for(people):
        seen, out = set(), []
        for n, e in people:
            if e.lower() in seen:
                continue
            seen.add(e.lower())
            out.append(f"ATTENDEE;CN={_ics_esc(n)};ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{e}")
        return out

    def start_for(role, details=""):
        """When each person should be there (2026-12-09, per Shruti): decorator at
        the venue handover; host, tattoo, face painting, hair styling 1 hour
        before the party; spy-party volunteers 1.5 hours before; other
        volunteers at the reporting time, else 1 hour before."""
        from datetime import timedelta as _td
        ev, ho = info.get("ev_dt"), info.get("ho_dt")
        if (role or "").lower().startswith("decor"):
            if ev:   # 3 hours before, not before the venue handover (2027-01-01)
                t3 = ev - _td(hours=3)
                return max(t3, ho) if ho else t3
            return ho or st
        if not ev:
            return info.get("rep_dt") or st
        return ev - _td(minutes=minutes_before(role, details, bool(info.get("is_spy"))))   # 2026-12-22 timings

    def ics_for(att_lines, desc, start=None):
        start = start or st
        return "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Wondershop Experiences//Party team//EN", f"METHOD:{method}", "CALSCALE:GREGORIAN",
        "BEGIN:VTIMEZONE", "TZID:Asia/Kolkata", "BEGIN:STANDARD", "DTSTART:19700101T000000",
        "TZOFFSETFROM:+0530", "TZOFFSETTO:+0530", "TZNAME:IST", "END:STANDARD", "END:VTIMEZONE",
        "BEGIN:VEVENT", f"UID:wse-party-{lead_id}@wondershopexperiences.com",
        f"SEQUENCE:{seq}",
        f"DTSTAMP:{datetime.utcnow().strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART;TZID=Asia/Kolkata:{fmt(start)}", f"DTEND;TZID=Asia/Kolkata:{fmt(en if en > start else start + timedelta(hours=4))}",
        f"SUMMARY:{_ics_esc(info['title'])}", f"LOCATION:{_ics_esc(location)}", f"DESCRIPTION:{_ics_esc(desc)}",
        f"ORGANIZER;CN=Wondershop Experiences:mailto:{org}"] + att_lines + [
        "STATUS:" + ("CANCELLED" if method == "CANCEL" else "CONFIRMED"),
        "BEGIN:VALARM", "TRIGGER:-PT12H", "ACTION:DISPLAY", "DESCRIPTION:Party tomorrow", "END:VALARM",
        "END:VEVENT", "END:VCALENDAR", ""])

    def when_for(start):
        return start.strftime("%a %d %b %Y, %I:%M %p").replace(" 0", " ") + " – " + en.strftime("%I:%M %p").lstrip("0")
    roster = "\n".join(f"- {c}{(' (' + d + ')') if d else ''}: {n} · reach {start_for(c, d).strftime('%I:%M %p').lstrip('0')}"
                       for n, c, d, _e in team)
    team_starts = [start_for(c, d) for _n, c, d, _e in team] or [st]
    earliest = min(team_starts + [st])
    word = "Cancelled" if method == "CANCEL" else ("Updated" if update else "Invitation")
    token = await _get_gmail_access_token()
    for email in to:
        me = next(((n, c, d) for n, c, d, e in team if e and e.lower() == email.lower()), None)
        my_start = start_for(me[1], me[2]) if me else earliest
        when = when_for(my_start)
        hi = f"Hi {me[0].split()[0]}," if me else "Hi team,"
        role = (f"You're on the team as {me[1]}.\n" + (f"Your duty / station: {me[2]}\n" if me[2] else "") + "\n") if me else ""
        text = (f"{hi}\n\n" + ("This party has been cancelled — the calendar event is removed.\n" if method == "CANCEL" else
                ("The details have changed — your calendar is updated.\n\n" if update else "") + role
                + f"Please reach by: {my_start.strftime('%I:%M %p').lstrip('0')}\n"
                + (f"Where: {venue}\n" if venue else "") + (f"Map: {maps}\n" if maps else "")
                + (f"Event Coordinator: {coord}\n" if coord else "")
                + (f"\nTeam:\n{roster}\n" if (roster and not me) else "") + "\nPlease tap Yes on the invite to confirm.")
                + "\n\nTeam Wondershop Experiences\n+91 90044 35362")
        msg = EmailMessage()
        msg["From"] = f"Wondershop Experiences <{org}>"
        msg["To"] = email
        msg["Subject"] = (info["title"] if method != "CANCEL"
                          else "Cancelled: " + info["title"].replace("Event Confirmed: ", "", 1))
        msg.set_content(text)
        # Guests can't see each other's emails (2026-11-29, per Shruti): each
        # person's copy lists only them + the team inbox; the team inbox's
        # copy lists everyone. Same event id, so it's still one event.
        if email.lower() in {x.lower() for x in INVITE_ONLY}:
            ics = ics_for(att_lines_for(attendees), desc_for(True), earliest)
        else:   # names hidden too (2026-11-29, per Shruti)
            ics = ics_for(att_lines_for([(me[0] if me else email, email), ("Wondershop Experiences", TEAM_INBOX)]),
                          desc_for(False, me[2] if me else "", my_start), my_start)
        msg.add_alternative(ics, subtype="calendar")
        msg.get_payload()[-1].set_param("method", method)
        msg.add_attachment(ics.encode("utf-8"), maintype="application", subtype="ics", filename="invite.ics")
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post("https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                                  headers={"Authorization": f"Bearer {token}"}, json={"raw": raw})
        if r.status_code not in (200, 201):
            raise Exception(f"Gmail API error {r.status_code}: {r.text[:200]}")


async def send_invites(lead_id: int, people: list, update: bool = False) -> dict:
    """2027-01-02, per Shruti — "too many emails no one reads": no invite
    emails any more. Parties reach Sid's and Shruti's calendars through
    routers/booking_calendar.py (as guests, without emails)."""
    return {"sent": [], "no_email": [], "failed": [], "off": True}


async def _send_invites_old(lead_id: int, people: list, update: bool = False) -> dict:
    """people = the newly added (name, role, details). One shared event: the
    new people and the team inbox get it (with the full team as attendees);
    on update=True everyone on it gets the updated event."""
    res = {"sent": [], "no_email": [], "failed": []}
    info = await _party_info(lead_id)
    if not info:
        res["failed"] = [f"{n} (no event date on the booking)" for n, _c, _d in people]
        return res
    team = await _team_people(lead_id)
    new_names = {n.strip().lower() for n, _c, _d in people}
    to = []
    for n, c, d, e in team:
        if update or n.lower() in new_names:
            if e:
                to.append(e); res["sent"].append(f"{n} ({e})")
            elif n.lower() in new_names:
                res["no_email"].append(n)
    to = list(INVITE_ONLY)   # 2026-12-22: team members no longer get invites
    res["sent"] = [f"{x}" for x in INVITE_ONLY]
    res["no_email"] = []
    try:
        await _send_party_invite(lead_id, info, team, to, update)
    except Exception:
        logger.exception(f"Lead #{lead_id}: party invite failed")
        res["failed"], res["sent"] = [x for x in res["sent"]], []
    logger.info(f"Lead #{lead_id}: party invite ({'update' if update else 'new'}) to {to}: {res}")
    return res


INVITE_SYNC_KEYS = {"venue", "venue_maps_link", "event_date", "event_time", "venue_handover_time", "packup_time", "status"}


async def refresh_invites(lead_id: int) -> dict:
    """Date / time / venue / Maps link changed (or cancelled): everyone on the
    party's single event gets the update in place."""
    try:
        if not await _team_people(lead_id):
            return {}
        return await send_invites(lead_id, [], update=True)
    except Exception:
        logger.exception(f"Lead #{lead_id}: invite refresh failed")
        return {}


def schedule_refresh(lead_id: int):
    import asyncio
    try:   # the booking's own event on contact@'s calendar (2026-12-07)
        from routers.booking_calendar import kick
        kick(lead_id)
    except Exception:
        logger.exception("couldn't schedule calendar sync")
    try:
        asyncio.get_running_loop().create_task(refresh_invites(lead_id))
    except Exception:
        logger.exception("couldn't schedule invite refresh")


async def invite_partner_upcoming(*names) -> dict:
    """A partner's email was added or changed: send their invite for every
    upcoming, not-cancelled party they're on as Host / Volunteer / Decor."""
    names = [n.strip().lower() for n in names if n and n.strip()]
    if not names:
        return {}
    rows = await database.fetch_all(
        """SELECT t.lead_id, t.person_name, t.role, t.assigned_to FROM event_team t JOIN leads l ON l.lead_id = t.lead_id
            WHERE LOWER(TRIM(t.person_name)) = ANY(:n) AND l.is_booking AND l.status <> 'Cancelled'
              AND l.event_date >= (NOW() AT TIME ZONE 'Asia/Kolkata')::date""", values={"n": names})
    out = {}
    for r in rows:
        if (r["role"] or "").strip().lower() not in INVITE_ROLES:
            continue
        out[r["lead_id"]] = await send_invites(r["lead_id"], [(r["person_name"].strip(), (r["role"] or "").strip(), (r["assigned_to"] or "").strip())])
    logger.info(f"Partner email updated — invites for upcoming parties: {out}")
    return out


def schedule_partner_invites(*names):
    import asyncio
    try:
        asyncio.get_running_loop().create_task(invite_partner_upcoming(*names))
    except Exception:
        logger.exception("couldn't schedule partner invites")


@router.post("/admin/event-team/{lead_id}/refresh-invites")
async def refresh_invites_now(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    """Re-send the party's calendar invite with the current times (2026-12-09)."""
    if _require_admin(x_admin_password) != "admin":
        raise HTTPException(status_code=403, detail="Admins only.")
    return await refresh_invites(lead_id)
