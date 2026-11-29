"""
Slack meeting bot: book lead discussion meetings as Google Calendar invites
(2026-11-29, per Shruti).

  "help create a slack bot to book appointments for lead discussions meetings.
   create a google invite, add contact@wondershopexperiences.com in cc. you
   should update venue, date, time, client no. and other details as available"
  Invitees: "if client email id is mentioned, then the client, otherwise the
  team member - it can be sid/shruti/mitika or anyone else". Channel: #leads.

POST in #leads (or reply in the thread of a lead post), starting with "meeting":

    meeting 1388 tomorrow 4pm at Juhu clubhouse with sid
    meeting Priya 9769939153 2 Dec 11:30am google meet priya@gmail.com
    meeting #1325 sat 5-6pm call with mitika  · agenda: decor options

  * which lead: #id / the lead number, the client's phone, or the parent's /
    child's name (asks with a numbered list if several match). In the thread
    of a lead post with one lead, no need to name it.
  * when: today / tomorrow / a weekday / "2 Dec"; "4pm", "16:30", "4-5pm";
    "for 1 hr" / "45 min" (default 30 min).
  * where: "at <place>" / "venue <place>" -> the invite's location; "google
    meet" / "online" / "video" -> a Meet link; "call" -> a phone call to the
    client's number.
  * who: every email typed (the client) — else the team member named (sid /
    shruti / mitika, settings.TEAM_EMAILS) — else whoever posted it. contact@
    is always on the invite (the bot creates it from that calendar).
  * the invite carries the client's name and number, child, party date /
    time / venue, kids, theme, budget, lead source, sales lead, the sales
    notes and a link to the lead. The lead's sales log notes the meeting.

REPLY in the bot's thread: "cancel" cancels it; a new day / time moves it;
an email or a team name adds them; "meet link" adds a Google Meet.

Needs the Google login (GMAIL_* on Railway) to include Calendar access: run
get_gmail_token.py again (it now asks for Gmail send + Calendar events) and
replace GMAIL_REFRESH_TOKEN on Railway.
"""
import json
import logging
import re
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import httpx

from config import settings
from database import database
from routers.slack_leads import slack_api, slack_user_name, clean_slack_text, IST, _last10
from routers.aisensy_webhook import _playbook_id, _playbook_log

logger = logging.getLogger(__name__)

CAL_API = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
TRIGGER = re.compile(r"^\s*(?:book\s+(?:a\s+)?)?(?:meeting|meet|appointment|appt|schedule\s+(?:a\s+)?(?:meeting|call))\b\s*[:\-–]?\s*", re.I)
DAY_OR_TIME = re.compile(r"\b(?:today|tonight|tomorrow|tmrw|mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|nesday|rsday|urday)?\b"
                         r"|\b\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)\b|\b\d{1,2}(?:st|nd|rd|th)?\s*(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", re.I)
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def is_meeting_request(text: str) -> bool:
    """"meeting / appointment ..." always. "meet ..." (2026-11-29: "meet marisha
    on Tuesday around 8.30-9 pm at her house") only when it gives a day or time
    and no phone number, so a lead posted as "Meet Shah (+91 98...)" stays a lead."""
    t = clean_slack_text(text or "")
    if not TRIGGER.match(t):
        return False
    if re.match(r"^\s*meet\b", t, re.I):
        return bool(DAY_OR_TIME.search(t)) and not re.search(r"\d[\d\s-]{8,}\d", t)
    return True


def _team() -> Dict[str, str]:
    """name / nickname -> email, from settings.TEAM_EMAILS ("sid=a@b.com, ...")."""
    out = {}
    for part in re.split(r"[,;\n]", settings.TEAM_EMAILS or ""):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and "@" in v:
                out[k.strip().lower()] = v.strip()
    return out


def _team_for_slack_user(uid: str) -> Optional[str]:
    for part in re.split(r"[,;\n]", settings.TEAM_SLACK_EMAILS or ""):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() == uid and "@" in v:
                return v.strip()
    return None


# ─── reading the request ───────────────────────────────────────────────────

def _day(text: str, today: date) -> Tuple[Optional[date], str]:
    t = text
    for word, delta in (("day after tomorrow", 2), ("today", 0), ("tonight", 0), ("tomorrow", 1), ("tmrw", 1), ("tmr", 1)):
        m = re.search(rf"\b{word}\b", t, re.I)
        if m:
            return today + timedelta(days=delta), (t[:m.start()] + " " + t[m.end():])
    m = re.search(r"\b(?:(next|this)\s+)?(mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|nesday|rsday|urday)?\b", t, re.I)
    if m:
        target = [w[:3] for w in WEEKDAYS].index(m.group(2)[:3].lower())
        ahead = (target - today.weekday()) % 7
        if m.group(1) and m.group(1).lower() == "next" and ahead == 0:
            ahead = 7
        return today + timedelta(days=ahead), (t[:m.start()] + " " + t[m.end():])
    from lead_details import find_date
    d, _w, rest = find_date(t, today, future=True)
    return d, rest


_T24 = re.compile(r"\b([01]?\d|2[0-3])[:.]([0-5]\d)\s*(?:-|–|to)\s*([01]?\d|2[0-3])[:.]([0-5]\d)\b|\b([01]?\d|2[0-3])[:.]([0-5]\d)\b(?!\s*(?:am|pm))", re.I)


def _time(text: str) -> Tuple[Optional[str], Optional[str], str]:
    from lead_details import find_time
    s, e, rest = find_time(text)
    if s:
        return s, e, rest
    m = _T24.search(text)
    if not m:
        return None, None, text
    rest = text[:m.start()] + " " + text[m.end():]
    if m.group(1):
        return f"{int(m.group(1)):02d}:{m.group(2)}", f"{int(m.group(3)):02d}:{m.group(4)}", rest
    return f"{int(m.group(5)):02d}:{m.group(6)}", None, rest


def parse_request(text: str, today: date) -> Dict[str, Any]:
    t = TRIGGER.sub("", clean_slack_text(text or ""), count=1)
    req: Dict[str, Any] = {"emails": [], "team": [], "online": False, "phone_call": False}
    # agenda / note
    m = re.search(r"(?:^|\s|·|\|)(?:agenda|note|notes|about|re)\s*[:\-–]\s*(.+)$", t, re.I | re.S)
    if m:
        req["agenda"] = m.group(1).strip()
        t = t[:m.start()]
    team = _team()
    for em in re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", t):
        e = em.lower().rstrip(".")
        if e in {v.lower() for v in team.values()}:
            req["team"].append(e)
        elif e != settings.EMAIL_TEAM.lower():
            req["emails"].append(e)
        t = t.replace(em, " ")
    for name in sorted(team, key=len, reverse=True):
        mm = re.search(rf"\b(?:with\s+|and\s+|\+\s*)?{re.escape(name)}\b", t, re.I)
        if mm:
            if team[name] not in req["team"]:
                req["team"].append(team[name])
            t = t[:mm.start()] + " " + t[mm.end():]
    if re.search(r"\b(?:g\s*-?meet|google\s*meet|meet\s*link|online|video\s*call|video|zoom|virtual)\b", t, re.I):
        req["online"] = True
        t = re.sub(r"\b(?:on\s+)?(?:g\s*-?meet|google\s*meet|meet\s*link|online|video\s*call|video|zoom|virtual)\b", " ", t, flags=re.I)
    elif re.search(r"\b(?:phone\s*call|on\s+call|call|telephonic)\b", t, re.I):
        req["phone_call"] = True
        t = re.sub(r"\b(?:phone\s*call|on\s+call|call|telephonic)\b", " ", t, flags=re.I)
    dm = re.search(r"\bfor\s+(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|m|min|mins|minutes)\b", t, re.I)
    if dm:
        n = float(dm.group(1))
        req["minutes"] = int(n * 60) if dm.group(2).lower().startswith("h") else int(n)
        t = t[:dm.start()] + " " + t[dm.end():]
    s, e, t = _time(t)
    req["start"], req["end"] = s, e
    d, t = _day(t, today)
    req["date"] = d
    lm = re.search(r"\b(?:at|venue|location|place|@)\s*[:\-–]?\s+(.+?)\s*(?=$|\bwith\b|\bon\b|\bfor\b)", t, re.I)
    if lm and lm.group(1).strip(" ,.-"):
        req["location"] = lm.group(1).strip(" ,.-")
        t = t[:lm.start()] + " " + t[lm.end():]
    pm = re.search(r"(\+?\d[\d\s-]{8,14}\d)", t)
    if pm and len(re.sub(r"\D", "", pm.group(1))) >= 10:
        req["phone"] = _last10(pm.group(1))
        t = t.replace(pm.group(1), " ")
    im = re.search(r"(?:#|\blead\s*#?\s*|\bbooking\s*#?\s*)(\d{1,7})\b", t, re.I) or re.search(r"(?<![\d:/.-])\b(\d{2,6})\b(?![\d:/.]|\s*(?:am|pm|th|st|nd|rd|kids|min|hr))", t, re.I)
    if im:
        req["lead_id"] = int(im.group(1))
        t = t[:im.start()] + " " + t[im.end():]
    words = [w for w in re.split(r"[\s,]+", t) if re.search(r"[A-Za-z]", w)
             and w.lower() not in ("with", "and", "the", "for", "on", "a", "an", "to", "of", "client", "party", "discussion",
                                   "lead", "meeting", "by", "at", "in", "from", "her", "him", "them", "us", "pm", "am")]
    req["name"] = words[0].strip(".'’").lower() if words else None
    return req


# ─── finding the lead ──────────────────────────────────────────────────────

LEAD_COLS = ("lead_id, parent_name, phone, email, child_names, child_ages, child_genders, event_date, event_time, "
             "venue, city, kids_count, theme, client_budget, lead_source, lead_source_platform, event_sales_lead, "
             "is_booking, status, COALESCE(lead_generated_at, created_on) AS gen")


async def find_leads(req: Dict[str, Any]) -> List[Any]:
    if req.get("lead_id"):
        r = await database.fetch_one(f"SELECT {LEAD_COLS} FROM leads WHERE lead_id = :id", {"id": req["lead_id"]})
        if r:
            return [r]
    if req.get("phone"):
        rows = await database.fetch_all(
            f"SELECT {LEAD_COLS} FROM leads WHERE RIGHT(regexp_replace(COALESCE(phone,''), '\\D', '', 'g'), 10) = :p "
            "ORDER BY COALESCE(lead_generated_at, created_on) DESC LIMIT 1", {"p": req["phone"]})
        if rows:
            return list(rows)
    if req.get("name") and len(req["name"]) >= 3:
        rows = await database.fetch_all(
            f"SELECT {LEAD_COLS} FROM leads WHERE (parent_name ILIKE :q OR child_names ILIKE :q) "
            "AND COALESCE(status, '') NOT IN ('Cancelled', 'Not Interested', 'DND', 'Raised by Mistake') "
            "AND COALESCE(lead_generated_at, created_on) > NOW() - INTERVAL '180 days' "
            "ORDER BY COALESCE(lead_generated_at, created_on) DESC LIMIT 6", {"q": f"%{req['name']}%"})
        exact = [r for r in rows if req["name"] in [w.lower() for w in re.split(r"[\s,&]+", f"{r['parent_name'] or ''} {r['child_names'] or ''}")]]
        return list(exact or rows)
    return []


# ─── the invite ────────────────────────────────────────────────────────────

def _fmt_t(hm: Optional[str]) -> str:
    if not hm:
        return ""
    try:
        h, m = map(int, str(hm).split(":")[:2])
        return f"{h % 12 or 12}{'' if m == 0 else ':%02d' % m} {'AM' if h < 12 else 'PM'}"
    except ValueError:
        return str(hm)


async def _lead_text(lead) -> Tuple[str, str]:
    """(event name, invite description) from the lead."""
    from event_naming import event_name
    name = event_name(lead)
    pb = await database.fetch_one("SELECT notes_special_instructions FROM lead_sales_playbook WHERE lead_id = :id",
                                  {"id": lead["lead_id"]})
    kids = ", ".join(x for x in [
        lead["child_names"], (f"age {lead['child_ages']}" if lead["child_ages"] else None), lead["child_genders"]] if x)
    party = " ".join(x for x in [
        lead["event_date"].strftime("%a, %d %b %Y") if lead["event_date"] else None, _fmt_t(lead["event_time"])] if x)
    try:
        budget = f"₹{float(lead['client_budget']):,.0f}" if lead["client_budget"] else None
    except (TypeError, ValueError):
        budget = None
    rows = [("Client", lead["parent_name"]), ("Client no.", lead["phone"]), ("Client email", lead["email"]),
            ("Birthday child", kids or None), ("Party date / time", party or None),
            ("Party venue", " · ".join(x for x in [lead["venue"], lead["city"]] if x) or None),
            ("Kids", lead["kids_count"]), ("Theme", lead["theme"]), ("Budget", budget),
            ("Lead source", lead["lead_source_platform"] or lead["lead_source"]), ("Sales lead", lead["event_sales_lead"])]
    desc = "\n".join(f"{k}: {v}" for k, v in rows if v not in (None, ""))
    if pb and (pb["notes_special_instructions"] or "").strip():
        desc += f"\n\nSales notes:\n{pb['notes_special_instructions'].strip()[:1500]}"
    desc += f"\n\nLead #{lead['lead_id']}: {settings.SITE_URL.rstrip('/')}/sales-leads.html?lead_id={lead['lead_id']}"
    return name, desc


async def _token() -> str:
    from routers.leads import _get_gmail_access_token
    return await _get_gmail_access_token()


async def _cal(method: str, url: str, body: Optional[dict] = None, params: Optional[dict] = None) -> dict:
    tok = await _token()
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.request(method, url, json=body, params=params, headers={"Authorization": f"Bearer {tok}"})
    if r.status_code in (401, 403):
        raise PermissionError("Google Calendar said no (HTTP %s). The Google login on Railway needs Calendar access — "
                              "run get_gmail_token.py again and update GMAIL_REFRESH_TOKEN." % r.status_code)
    if r.status_code >= 300:
        raise RuntimeError(f"Google Calendar error {r.status_code}: {r.text[:200]}")
    return r.json() if r.text else {}


def _when(d: date, start: str, end: Optional[str], minutes: Optional[int]) -> Tuple[datetime, datetime]:
    h, m = map(int, start.split(":"))
    st = datetime(d.year, d.month, d.day, h, m)
    if end:
        eh, em = map(int, end.split(":"))
        en = datetime(d.year, d.month, d.day, eh, em)
        if en <= st:
            en = st + timedelta(minutes=minutes or 30)
    else:
        en = st + timedelta(minutes=minutes or 30)
    return st, en


def _attendees(req: Dict[str, Any], poster_email: Optional[str]) -> List[str]:
    """Client email(s) typed; else the team member(s) named; else the poster.
    contact@ always (it's also the organiser)."""
    people = list(req["emails"]) or list(req["team"]) or ([poster_email] if poster_email else [])
    if req["emails"] and req["team"]:
        people += req["team"]
    out = []
    for e in people + [settings.EMAIL_TEAM]:
        if e and e.lower() not in [x.lower() for x in out]:
            out.append(e)
    return out


async def create_meeting(lead, req: Dict[str, Any], who: str, poster_email: Optional[str]) -> Dict[str, Any]:
    name, desc = await _lead_text(lead)
    st, en = _when(req["date"], req["start"], req.get("end"), req.get("minutes"))
    location = req.get("location") or (f"Phone call — {lead['phone']}" if req.get("phone_call") and lead["phone"] else None)
    # "at her house B3-1403" -> the client's home, with the lead's venue / area (2026-11-29)
    if location and re.search(r"\b(?:her|his|their|client'?s?|parent'?s?)\s+(?:house|home|place|residence|flat)\b", location, re.I):
        rest = re.sub(r"\b(?:her|his|their|client'?s?|parent'?s?)\s+(?:house|home|place|residence|flat)\b", "", location, flags=re.I).strip(" ,-")
        location = ", ".join(x for x in [f"{lead['parent_name'] or 'Client'}'s home", rest, lead["venue"], lead["city"]] if x)
    if req.get("agenda"):
        desc = f"Agenda: {req['agenda']}\n\n" + desc
    desc += f"\n\nBooked by {who} on Slack."
    body = {
        "summary": f"Wondershop · party discussion · {name}" + (f" ({lead['parent_name']})" if lead["parent_name"] and lead["parent_name"].split()[0].lower() not in name.lower() else ""),
        "description": desc,
        "start": {"dateTime": st.isoformat(), "timeZone": "Asia/Kolkata"},
        "end": {"dateTime": en.isoformat(), "timeZone": "Asia/Kolkata"},
        "attendees": [{"email": e} for e in _attendees(req, poster_email)],
        "reminders": {"useDefault": True},
    }
    if location:
        body["location"] = location
    if req.get("online"):
        body["conferenceData"] = {"createRequest": {"requestId": uuid.uuid4().hex, "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
    ev = await _cal("POST", CAL_API, body, params={"sendUpdates": "all", "conferenceDataVersion": 1})
    try:
        await _playbook_log(await _playbook_id(lead["lead_id"]), "updated",
                            f"Meeting booked for {st.strftime('%a %d %b, %I:%M %p')} by {who} on Slack"
                            + (f" · {location}" if location else "") + (" · Google Meet" if req.get("online") else ""))
    except Exception:
        logger.exception("Meeting: couldn't write the sales log")
    return {"event": ev, "start": st, "end": en, "name": name, "attendees": body["attendees"], "location": location}


def _summary_text(res: Dict[str, Any], lead) -> str:
    ev, st, en = res["event"], res["start"], res["end"]
    lines = [f"📅 *Meeting booked* — {res['name']} (lead #{lead['lead_id']})",
             f"🕑 {st.strftime('%a, %d %b')} · {_fmt_t(st.strftime('%H:%M'))}–{_fmt_t(en.strftime('%H:%M'))}"]
    if res.get("location"):
        lines.append(f"📍 {res['location']}")
    if ev.get("hangoutLink"):
        lines.append(f"🎥 Google Meet: {ev['hangoutLink']}")
    lines.append("👥 Invited: " + ", ".join(a["email"] for a in res["attendees"]))
    if lead["phone"]:
        lines.append(f"📞 Client: {lead['parent_name'] or ''} · {lead['phone']}")
    if ev.get("htmlLink"):
        lines.append(f"<{ev['htmlLink']}|Open in Google Calendar>")
    lines.append("_Reply here: `cancel`, a new day / time to move it, an email or sid / shruti / mitika to add them, `meet link` to add Google Meet._")
    return "\n".join(lines)


# ─── Slack entry points (routed from routers/slack_leads.py) ──────────────

async def _post(channel: str, thread: str, text: str) -> None:
    await slack_api("chat.postMessage", channel=channel, thread_ts=thread, text=text[:3900], unfurl_links=False)


async def _remember(channel: str, ts: str, lead_id: Optional[int], event_id: Optional[str], pending: Optional[dict]) -> None:
    await database.execute(
        """INSERT INTO slack_meeting_posts (channel, ts, lead_id, event_id, pending) VALUES (:c, :t, :l, :e, CAST(:p AS JSONB))
           ON CONFLICT (channel, ts) DO UPDATE SET lead_id = EXCLUDED.lead_id, event_id = EXCLUDED.event_id, pending = EXCLUDED.pending""",
        {"c": channel, "t": ts, "l": lead_id, "e": event_id, "p": json.dumps(pending, default=str) if pending else None})


async def _poster_email(uid: str) -> Optional[str]:
    return _team_for_slack_user(uid)


async def _book(channel: str, thread: str, req: Dict[str, Any], lead, ev_user: str) -> None:
    missing = [x for x, ok in (("the day", req.get("date")), ("the time", req.get("start"))) if not ok]
    if missing:
        await _post(channel, thread, f"🗓 Got lead #{lead['lead_id']} ({lead['parent_name']}). I still need {' and '.join(missing)} — "
                                     "reply e.g. `tomorrow 4pm` or `2 Dec 11:30am`.")
        await _remember(channel, thread, lead["lead_id"], None, {"req": {k: v for k, v in req.items()}})
        return
    who = await slack_user_name(ev_user or "")
    try:
        res = await create_meeting(lead, req, who, await _poster_email(ev_user or ""))
    except Exception as exc:
        logger.exception("Meeting: create failed")
        await _post(channel, thread, f"⚠️ Couldn't create the invite: {str(exc)[:300]}")
        return
    await _remember(channel, thread, lead["lead_id"], res["event"].get("id"), None)
    await _post(channel, thread, _summary_text(res, lead))


async def handle_message(ev: Dict[str, Any], lead_id: Optional[int] = None) -> None:
    """A 'meeting ...' post in #leads, or in the thread of a lead post
    (lead_id given)."""
    channel = ev.get("channel")
    thread = ev.get("thread_ts") or ev.get("ts")
    today = datetime.now(IST).date()
    req = parse_request(ev.get("text") or "", today)
    if lead_id and not req.get("lead_id"):
        req["lead_id"] = lead_id
    leads = await find_leads(req)
    if not leads:
        await _post(channel, thread, "🗓 Which lead is this meeting for? Add the lead number (`#1388`), the client's number "
                                     "or name, e.g. `meeting 1388 tomorrow 4pm at Juhu with sid`.")
        await _remember(channel, thread, None, None, {"req": req, "candidates": []})
        return
    if len(leads) > 1:
        lines = ["🤔 Which lead? Reply with the number:"]
        for i, r in enumerate(leads, start=1):
            lines.append(f"*{i}.* #{r['lead_id']} {r['parent_name'] or ''} · {r['phone'] or ''}"
                         + (f" · {r['child_names']}" if r["child_names"] else "") + (f" · party {r['event_date']:%d %b}" if r["event_date"] else ""))
        await _post(channel, thread, "\n".join(lines))
        await _remember(channel, thread, None, None, {"req": req, "candidates": [r["lead_id"] for r in leads]})
        return
    await _book(channel, thread, req, leads[0], ev.get("user"))


async def handle_thread(ev: Dict[str, Any], post: Dict[str, Any]) -> None:
    """A reply in one of the bot's meeting threads."""
    channel, thread = ev.get("channel"), ev.get("thread_ts")
    text = clean_slack_text(ev.get("text") or "").strip()
    if not text:
        return
    today = datetime.now(IST).date()
    pending = post.get("pending")
    pending = json.loads(pending) if isinstance(pending, str) else pending
    if pending and not post.get("event_id"):
        req = pending.get("req") or {}
        for k in ("date",):
            if isinstance(req.get(k), str):
                try:
                    req[k] = date.fromisoformat(req[k][:10])
                except ValueError:
                    req[k] = None
        cands = pending.get("candidates")
        lead = None
        m = re.fullmatch(r"\s*#?(\d{1,7})\.?\s*", text)
        if cands and m and 1 <= int(m.group(1)) <= len(cands):
            lead_id = cands[int(m.group(1)) - 1]
        elif m and not post.get("lead_id"):
            lead_id = int(m.group(1))
        else:
            lead_id = post.get("lead_id")
            more = parse_request("meeting " + text, today)
            for k, v in more.items():
                if v and not req.get(k):
                    req[k] = v
            if not lead_id:
                found = await find_leads(more)
                lead_id = found[0]["lead_id"] if len(found) == 1 else None
        if lead_id:
            lead = await database.fetch_one(f"SELECT {LEAD_COLS} FROM leads WHERE lead_id = :id", {"id": lead_id})
        if not lead:
            await _post(channel, thread, "Reply with the number from the list, or the lead number (e.g. `#1388`).")
            return
        await _book(channel, thread, req, lead, ev.get("user"))
        return
    if not post.get("event_id"):
        return
    eid = post["event_id"]
    url = f"{CAL_API}/{eid}"
    who = await slack_user_name(ev.get("user") or "")
    try:
        if re.fullmatch(r"\s*(?:cancel|cancelled|cancel it|delete|call off)\b.*", text, re.I):
            await _cal("DELETE", url, params={"sendUpdates": "all"})
            await database.execute("UPDATE slack_meeting_posts SET event_id = NULL WHERE channel = :c AND ts = :t", {"c": channel, "t": thread})
            if post.get("lead_id"):
                await _playbook_log(await _playbook_id(post["lead_id"]), "updated", f"Meeting cancelled by {who} on Slack")
            await _post(channel, thread, "❌ Meeting cancelled — everyone invited has been told.")
            return
        req = parse_request("meeting " + text, today)
        cur = await _cal("GET", url)
        patch: Dict[str, Any] = {}
        done = []
        if req.get("start") or req.get("date"):
            old_st = datetime.fromisoformat(cur["start"]["dateTime"][:19])
            old_en = datetime.fromisoformat(cur["end"]["dateTime"][:19])
            d = req.get("date") or old_st.date()
            start = req.get("start") or old_st.strftime("%H:%M")
            mins = req.get("minutes") or int((old_en - old_st).total_seconds() // 60)
            st, en = _when(d, start, req.get("end"), mins)
            patch["start"] = {"dateTime": st.isoformat(), "timeZone": "Asia/Kolkata"}
            patch["end"] = {"dateTime": en.isoformat(), "timeZone": "Asia/Kolkata"}
            done.append(f"moved to {st:%a, %d %b} · {_fmt_t(st.strftime('%H:%M'))}")
        add = req["emails"] + req["team"]
        if add:
            have = [a.get("email", "").lower() for a in cur.get("attendees") or []]
            new = [e for e in add if e.lower() not in have]
            if new:
                patch["attendees"] = (cur.get("attendees") or []) + [{"email": e} for e in new]
                done.append("added " + ", ".join(new))
        if req.get("location"):
            patch["location"] = req["location"]; done.append(f"place → {req['location']}")
        params = {"sendUpdates": "all"}
        if req.get("online") and not cur.get("hangoutLink"):
            patch["conferenceData"] = {"createRequest": {"requestId": uuid.uuid4().hex, "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
            params["conferenceDataVersion"] = 1
            done.append("Google Meet added")
        if not patch:
            await _post(channel, thread, "I didn't catch a change. Reply `cancel`, a new day / time (e.g. `tomorrow 5pm`), "
                                         "an email or sid / shruti / mitika to invite, or `meet link`.")
            return
        upd = await _cal("PATCH", url, patch, params=params)
        if post.get("lead_id"):
            await _playbook_log(await _playbook_id(post["lead_id"]), "updated", f"Meeting {'; '.join(done)} by {who} on Slack")
        extra = f"\n🎥 Google Meet: {upd['hangoutLink']}" if upd.get("hangoutLink") and "Google Meet added" in done else ""
        await _post(channel, thread, "✏️ Meeting " + "; ".join(done) + " — invites updated." + extra)
    except Exception as exc:
        logger.exception("Meeting: update failed")
        await _post(channel, thread, f"⚠️ Couldn't update the invite: {str(exc)[:300]}")
