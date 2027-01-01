"""
Host checklist — 2026-12-05, per Shruti (after Netra's party: the tattoo
artist and hair stylist didn't put out their station easels, though they were
there).

  "make a page for host to check all things - even for spy parties, which
   includes who is at what station, what all needs to be there on each station"

One checklist per booking, pre-filled from the booking (ops can edit):
  * Welcome & entry, Decor (the decor job card's components + who gets them),
    one station per activity (who's on it from Partners & expenses, items to
    check — every station needs its easel / standee), Cake & return gifts,
    and for spy parties every spy station (room, activity, volunteer, envelopes).
The host opens host-checklist.html?t=<token> on the phone (no login) and
ticks each item; ticks are saved with the time, and the booking page shows
progress.

  GET  /api/admin/host-checklist/{lead_id}          saved or freshly built
  POST /api/admin/host-checklist/{lead_id}          save stations (makes the link)
  GET  /api/admin/host-checklist/{lead_id}/rebuild  rebuild from the booking (not saved)
  GET  /api/host-checklist/{token}                  host's page
  POST /api/host-checklist/{token}/tick             tick / untick an item
Table host_checklists (migration 097).
"""
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from database import database
from routers.admin import _require_admin, _to_ist_str

logger = logging.getLogger(__name__)
router = APIRouter()
IST = timezone(timedelta(hours=5, minutes=30))
SITE = "https://www.wondershopexperiences.com"
EASEL = "Station easel / standee in place"

# Items by activity (matched on words in the activity name), plus the easel.
ACTIVITY_ITEMS = [
    (r"tattoo", ["Table + 2 chairs", "Tattoo stencils & colours", "Sanitiser & wipes"]),
    (r"hair|braid|nail|makeup|make-up|face paint", ["Table, chair & mirror", "Accessories / colours laid out", "Sanitiser & wipes"]),
    (r"popcorn|cotton candy|candy floss|fondue|chocolate|ice ?cream|snow ?cone|slush",
     ["Machine on and working", "Table with cloth", "Cups / sticks / plates ready", "Extension board + plug point"]),
    (r"art|craft|slime|paint|clay|pottery|canvas|diy|jewel", ["Tables & mats laid out", "One kit per child ready", "Wipes & dustbin"]),
    (r"inflatable|bouncy|ball house|ball pit|trampoline|soft play", ["Blower on, fully inflated", "Mats around it", "Shoes-off area"]),
    (r"magic|puppet|ventriloquist|bubble|show", ["Show area cleared, kids' seating in front", "Mic / speaker working", "Performer reported on time"]),
    (r"mascot", ["Mascot dressed & ready before entry", "Handler with the mascot"]),
    (r"photo|booth|polaroid", ["Booth / backdrop set up", "Props laid out", "Printer / camera charged"]),
    (r"game|host|treasure|hunt", ["Game props ready", "Prizes counted"]),
]


def _items_for(name: str) -> List[str]:
    n = (name or "").lower()
    for rx, items in ACTIVITY_ITEMS:
        if re.search(rx, n):
            return [EASEL] + items
    return [EASEL, "Materials ready", "Station clean & tidy"]


def _key(label: str, taken: set) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (label or "station").lower()).strip("-")[:30] or "station"
    k, i = base, 2
    while k in taken:
        k, i = f"{base}-{i}", i + 1
    taken.add(k)
    return k


def _s(v, n=200) -> str:
    return str(v or "").strip()[:n]


def _j(v, default):
    if v is None:
        return default
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return default


def _base(name: str) -> str:
    return re.sub(r"\s*\(.*$", "", name or "").strip().lower()


async def build_default(lead_id: int, pw: Optional[str]) -> List[dict]:
    from routers.admin import get_booking_detail
    from routers.event_team import team_rows
    d = await get_booking_detail(lead_id, pw)
    f = {x["field_key"]: x for s in d.get("sections") or [] for x in s.get("fields") or []}

    def val(k):
        x = f.get(k) or {}
        if x.get("removed"):
            return ""
        v = x.get("assigned_value") if x.get("is_direct_write") and x.get("assigned_value") else x.get("customer_choice")
        return str(v or "").strip()

    team = await team_rows(lead_id)
    taken, out = set(), []

    def who_for(*words) -> str:
        names = []
        for r in team:
            blob = f"{r['category'] or ''} {r['details'] or ''}".lower()
            if any(w and w in blob for w in words) and (r["partner"] or "").strip():
                names.append(r["partner"].strip())
        return ", ".join(dict.fromkeys(names))

    host = who_for("host")
    NO = ("", "no selection", "none", "no", "not required", "not selected")
    has = lambda k: val(k).lower() not in NO

    # Short & crisp (2026-12-22, per Shruti): Decor · Engagement · Host.
    # ── Decor ──
    decor = []
    if has("addon_decor_welcome") or has("addon_decor_welcome_board"):
        decor.append("Welcome board — pick up from the decor job card")
    decor.append("A4 poster — pick up from the decor job card")
    pic = None
    if has("svc_decor"):
        decor.append("Main decor (backdrop) — matches the picture")
        try:
            from ops_sheet import _decor_photo
            pic = await _decor_photo(lead_id, val("svc_decor"), None)
        except Exception:
            logger.exception(f"Lead #{lead_id}: host checklist couldn't get the decor picture")
    try:
        card = await database.fetch_one("SELECT data FROM decor_job_cards WHERE lead_id = :id", values={"id": lead_id})
        for c in (_j(card["data"], {}).get("components") or []) if card else []:
            if c.get("on") and c.get("label"):
                lbl = str(c["label"]).strip()
                if not re.search(r"backdrop|welcome board|a4 poster", lbl, re.I):
                    decor.append(lbl + (f" ({c['qty']})" if c.get("qty") else ""))
    except Exception:
        logger.exception(f"Lead #{lead_id}: host checklist couldn't read the decor job card")
    out.append({"key": _key("Decor", taken), "name": "Decor", "who": "", "items": decor, "pic": pic})

    # ── Engagement ──
    eng = []
    acts = [a.strip() for a in re.split(r",(?![^(]*\))", val("svc_activities")) if a.strip()]
    acts += [t.get("name") for t in (d.get("to_be_confirmed") or [])
             if t.get("kind") == "custom" and str(t.get("status") or "").lower() != "removed" and t.get("name")]
    spy = None
    try:
        spy = await database.fetch_one(
            "SELECT station_setup FROM spy_clue_jobs WHERE lead_id = :id ORDER BY id DESC LIMIT 1", values={"id": lead_id})
    except Exception:
        logger.exception(f"Lead #{lead_id}: host checklist couldn't read the spy setup")
    for a in acts:
        name = re.sub(r"\s*\(.*$", "", a).strip() or a
        name = re.sub(r"\s+x\d+$", "", name)
        if "spy" in name.lower():
            eng.append("Spy — pick up from the spy clues setup")
            continue
        base = _base(name)
        who = who_for(base, base.split()[0] if base else "")
        eng.append(name + (f" — {who}" if who else ""))
    if spy:
        if not any(x.startswith("Spy") for x in eng):
            eng.append("Spy — pick up from the spy clues setup")
        for n, st in enumerate(_j(spy["station_setup"], []), 1):
            bits = [st.get("room") or f"Station {n}", st.get("activity") or "", st.get("volunteer") or ""]
            eng.append(f"{n}. " + " — ".join(b for b in bits if b))
    if eng:
        out.append({"key": _key("Engagement", taken), "name": "Engagement", "who": "", "items": eng})

    # ── the rest, in Shruti's order (2027-01-01); empty = Not applicable ──
    def sec(key, name, items, who=""):
        out.append({"key": key, "name": name, "who": who, "items": [i for i in items if i]})
    # Furniture (2027-01-01, per Shruti) — from the venue form where we have it
    fur = []
    try:
        vi = await database.fetch_one("SELECT answers FROM venue_info WHERE lead_id = :id", values={"id": lead_id})
        va = _j(vi["answers"], {}) if vi else {}
    except Exception:
        va = {}
    vt = str(va.get("venue_tables") or "")
    if vt == "yes":
        fur.append("Venue tables in place" + (f" — {va.get('venue_tables_count')}" if va.get("venue_tables_count") else ""))
    elif vt == "no":
        fur.append("Our own tables set up (venue has none)")
    else:
        fur.append("Tables for every station set up")
    fur += ["Chairs / mats for the kids", "Cake table ready", "Seating for parents",
            "Furniture back in place at packup"]
    sec("furniture", "Furniture", fur)
    sec("music", "Music", [f"DJ setup — {val('svc_dj')}" if has("svc_dj") else "",
                           "Sound check before guests arrive" if has("svc_dj") else ""], who_for("dj", "music"))
    entry = val("child_entry")
    sec("entry", "Birthday child entry plan", [f"Entry plan: {entry[:300]}" if entry else "",
                                               "Entry music cued & tested" if entry else ""])
    sec("gifts", "Gifts", [f"Return gifts: {val('svc_gifts')[:160]} — counted & kept aside" if has("svc_gifts") else ""])
    sec("host-gifts", "Host gifts", ["Gifts from the client — collect & keep safe"])
    sec("cake", "Cake", ([f"Cake: {val('svc_cake')[:120]}" if has("svc_cake") else "Cake from the client — where it is, when it's cut"]
                         + ["Cake table: knife, candles, lighter, plates, tissues"]))
    sec("pinata", "Piñata", [f"Piñata: {val('svc_pinata')[:120]} — filled & hung safely" if has("svc_pinata") else ""])
    sec("photo", "Photographer", [f"Photographer: {val('svc_photo')[:120]} — knows the key moments" if has("svc_photo") else ""],
        who_for("photo"))
    notes = [x for x in (val("notes_changes_updates"), val("notes_special_instructions")) if x]
    sec("notes", "Last-minute client requests / ops notes", [n[:300] for n in notes])
    return out


def clean(stations) -> List[dict]:
    taken, out = set(), []
    for s in (stations or [])[:30]:
        if not isinstance(s, dict) or not _s(s.get("name"), 80) or str(s.get("key") or "").startswith("auto-"):
            continue
        k = re.sub(r"[^a-z0-9-]", "", _s(s.get("key"), 40).lower())
        if not k or k in taken:
            k = _key(_s(s.get("name"), 80), taken)
        taken.add(k)
        pic = _s(s.get("pic"), 500)
        out.append({"key": k, "name": _s(s.get("name"), 80), "who": _s(s.get("who"), 120),
                    "items": [_s(x, 160) for x in (s.get("items") or [])[:30] if _s(x, 160)],
                    "pic": pic if pic.startswith("https://") else ""})
    return out


async def _row(lead_id: int):
    return await database.fetch_one("SELECT * FROM host_checklists WHERE lead_id = :id", values={"id": lead_id})


async def _plans(lead_id: int) -> list:
    """Floor plans for the Furniture section: the one uploaded here (picture)
    and the venue portal's drawn plans."""
    out = []
    try:
        r = await database.fetch_one("SELECT token, (fp_data IS NOT NULL) AS has FROM host_checklists WHERE lead_id = :id", values={"id": lead_id})
        if r and r["has"]:
            out.append({"name": "Floor plan", "img": f"https://wondershop-website-production.up.railway.app/api/host-checklist/{r['token']}/floor-plan"})
    except Exception:
        pass
    try:
        from routers.decor_jobs import _floor_plans
        out += [{"name": p["name"], "map": p["map"]} for p in await _floor_plans(lead_id)]
    except Exception:
        logger.exception(f"Lead #{lead_id}: host checklist couldn't read the floor plans")
    return out


STANDARD = ["auto-client", "auto-hygiene", "decor", "furniture", "engagement", "music", "entry", "gifts", "host-gifts", "cake", "pinata", "photo", "notes",
            "auto-briefing"]


async def live(lead_id: int, stations: list) -> list:
    """The saved list plus the parts that always follow the booking
    (2027-01-01, per Shruti — #1512): the host's name from Partners &
    expenses, "Meet the client", and for spy parties one line per station
    (station name — game — volunteer) from the spy matrix, else from the
    Station rows on Partners & expenses. Auto sections are never stored."""
    from routers.event_team import team_rows
    try:
        team = [r for r in await team_rows(lead_id) if (r.get("partner") or "").strip()]
    except Exception:
        team = []
    hosts = ", ".join(dict.fromkeys(r["partner"].strip() for r in team if (r.get("category") or "").strip().lower().startswith("host")))
    # Team briefing (2027-01-01, per Shruti — #1512), always first
    try:
        lead = await database.fetch_one(
            """SELECT l.theme, COALESCE((SELECT o.customer_choice_override FROM booking_field_overrides o
                      WHERE o.lead_id = l.lead_id AND o.field_key = 'svc_activities' LIMIT 1), '') AS acts
               FROM leads l WHERE l.lead_id = :id""", values={"id": lead_id})
        blob = f"{(lead or {})['theme'] if lead else ''} {(lead or {})['acts'] if lead else ''}".lower()
    except Exception:
        blob = ""
    brief = ["Walk the team through every station", "Explain any new games", "Bad touch — what to watch for, whom to tell",
             "Medical help — first-aid kit, nearest clinic", "Event flow & timings", "Chants (if we're doing them)"]
    if re.search(r"scavenger|horcrux|spy|treasure", blob):
        brief.append("Scavenger / Horcrux hunt — rules & hiding spots")
    # Hygiene & team (2027-01-01, per Shruti): answers, not just ticks —
    # "No" asks who / what and becomes a red flag.
    hygiene = {"key": "auto-hygiene", "name": "Hygiene & team", "who": "", "auto": True,
               "items": ["Team ready by", "No garbage on the floor", "Team neatly dressed — Wondershop T-shirt, hair tied",
                         "Proper dress code", "Host badge on", "Host folder with the host", "App set up on the host's phone",
                         "Everyone on time"],
               "types": ["time", "yn", "yn", "yn", "yn", "yn", "yn", "yn"],
               "ask": ["", "What / where?", "Who isn't?", "Who isn't?", "What happened?", "What's missing?", "What's not working?", "Who was late?"]}
    # one tick for the whole briefing (2027-01-01, per Shruti) — the points are bullets
    briefing = {"key": "auto-briefing", "name": "Team briefing", "who": hosts, "auto": True, "bullets": brief,
                "items": ["Team briefing done — covered all the points above"]}
    client = {"key": "auto-client", "name": "Meet the client", "who": hosts, "auto": True,
              "items": ["Meet the client — introduce yourself, confirm timings & the plan"]}
    spy = []
    by_no = {}
    for r in team:
        m = re.search(r"station\s*(\d+)", f"{r.get('details') or ''} {r.get('category') or ''}", re.I)
        if m:
            by_no.setdefault(int(m.group(1)), r["partner"].strip())
    try:
        job = await database.fetch_one(
            "SELECT station_setup FROM spy_clue_jobs WHERE lead_id = :id ORDER BY id DESC LIMIT 1", values={"id": lead_id})
        if not job:   # jobs made without the booking: same date + the child's name in the title
            ld = await database.fetch_one("SELECT event_date, child_names FROM leads WHERE lead_id = :id", values={"id": lead_id})
            child = (str(ld["child_names"] or "").split(",")[0].strip().split(" ")[0]) if ld else ""
            if ld and ld["event_date"] and child:
                job = await database.fetch_one(
                    "SELECT station_setup FROM spy_clue_jobs WHERE event_date = :d AND title ILIKE :c ORDER BY id DESC LIMIT 1",
                    values={"d": ld["event_date"], "c": f"%{child}%"})
        for n, x in enumerate(_j(job["station_setup"], []) if job else [], 1):
            who = by_no.get(n) or x.get("volunteer") or ""
            bits = [x.get("room") or f"Station {n}", x.get("activity") or "", who]
            spy.append(" — ".join(b for b in bits if b))
    except Exception:
        logger.exception(f"Lead #{lead_id}: host checklist couldn't read the spy matrix")
    if not spy:
        spy = [f"Station {n} — {w}" for n, w in sorted(by_no.items())]

    # Standard sections (2027-01-01, per Shruti): saved edits win; sections
    # a saved list doesn't have yet come from a fresh build of the booking.
    saved = {x.get("key"): dict(x) for x in stations or []}
    fresh = {}
    if any(k not in saved for k in STANDARD):
        try:
            from config import settings
            fresh = {x["key"]: x for x in await build_default(lead_id, settings.ADMIN_PASSWORD)}
        except Exception:
            logger.exception(f"Lead #{lead_id}: host checklist couldn't build the standard sections")
    legacy = saved.pop("host", None)   # old "Host" section → its points go to Host gifts
    if legacy and "host-gifts" not in saved:
        items = [i for i in legacy.get("items") or [] if not i.lower().startswith("birthday child entry")]
        if items:
            saved["host-gifts"] = {"key": "host-gifts", "name": "Host gifts", "who": "", "items": items}
    order = []
    for k in STANDARD:
        if k == "auto-briefing":
            order.append(briefing); continue
        if k == "auto-client":
            order.append(client); continue
        if k == "auto-hygiene":
            order.append(hygiene); continue
        sec = saved.pop(k, None) or fresh.get(k)
        if not sec:
            continue
        sec = dict(sec)
        if k == "furniture":
            sec["plans"] = await _plans(lead_id)
        if k == "engagement":
            from ops_sheet import activity_coverage
            names = [r["partner"].strip() for r in team]
            items = []
            for it in sec.get("items") or []:
                base = re.split(r"\s+[-—–]\s+", it)[0]
                if "spy" in base.lower() or any(n.lower() in it.lower() for n in names):
                    items.append(it); continue
                who = [w for _a, ws in activity_coverage([base], [r for r in team if not re.search(r"station\s*\d", r.get("details") or "", re.I)]) for w in ws]
                items.append(it + (f" — {', '.join(who)}" if who else ""))
            sec["items"] = items
        if k == "decor":
            sec["who"] = ""   # the host doesn't need the decorator's name
            sec["items"] = [i for i in sec.get("items") or [] if not re.search(r"wondershop t-?shirt", i, re.I)]   # now under Hygiene
        order.append(sec)
        if k == "engagement" and spy:
            order.append({"key": "auto-spy", "name": "🕵️ Spy stations", "who": "", "auto": True, "items": spy})
    if spy and not any(x["key"] == "auto-spy" for x in order):
        order.insert(1, {"key": "auto-spy", "name": "🕵️ Spy stations", "who": "", "auto": True, "items": spy})
    extra = list(saved.values())   # sections you added yourself
    at = next((i for i, x in enumerate(order) if x["key"] == "auto-briefing"), len(order))
    order[at:at] = extra
    live_ = [x for x in order if x.get("items")]
    na = [dict(x, items=[], na=True) for x in order if not x.get("items")]
    return live_ + na


def _progress(stations, ticks) -> dict:
    total = sum(len(s["items"]) for s in stations)
    done = sum(1 for s in stations for i in range(len(s["items"])) if (ticks.get(f"{s['key']}|{i}") or {}).get("done"))
    flags = [f"{s['name']}: {s['items'][i]}" + (f" — {t.get('note')}" if t.get("note") else "")
             for s in stations for i in range(len(s["items"]))
             for t in [ticks.get(f"{s['key']}|{i}") or {}] if t.get("flag")]
    return {"done": done, "total": total, "flags": flags}


def _link(token: str) -> str:
    return f"{SITE}/host-checklist.html?t={token}"


class SaveIn(BaseModel):
    stations: list = []
    changed_by: Optional[str] = None


class TickIn(BaseModel):
    key: str
    done: bool = True
    by: Optional[str] = None
    flag: bool = False          # red flag: something missing / wrong (2027-01-01)
    note: Optional[str] = None
    value: Optional[str] = None  # e.g. "team ready by" time


def _admin(pw):
    if _require_admin(pw) != "admin":
        raise HTTPException(status_code=403, detail="Admins only.")


@router.get("/admin/host-checklist/{lead_id}")
async def admin_get(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    r = await _row(lead_id)
    if not r:
        st = await build_default(lead_id, x_admin_password)
        return {"saved": False, "stations": st, "auto": [x for x in await live(lead_id, []) if x.get("auto")],
                "ticks": {}, "progress": _progress(await live(lead_id, st), {})}
    st, ticks = _j(r["stations"], []), _j(r["ticks"], {})
    full = await live(lead_id, st)
    return {"saved": True, "stations": st, "auto": [x for x in full if x.get("auto")], "full": full, "ticks": ticks,
            "progress": _progress(full, ticks), "link": _link(r["token"]),
            "updated_at": _to_ist_str(r["updated_at"]), "updated_by": r["updated_by"],
            "opened_at": _to_ist_str(r["opened_at"])}


@router.get("/admin/host-checklist/{lead_id}/rebuild")
async def admin_rebuild(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    return {"stations": await build_default(lead_id, x_admin_password)}


@router.post("/admin/host-checklist/{lead_id}")
async def admin_save(lead_id: int, body: SaveIn, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    st = clean(body.stations)
    if not st:
        raise HTTPException(status_code=400, detail="Add at least one station.")
    r = await _row(lead_id)
    if r:
        await database.execute("UPDATE host_checklists SET stations = CAST(:s AS JSONB), updated_at = NOW(), updated_by = :by WHERE id = :id",
                               values={"s": json.dumps(st), "by": _s(body.changed_by, 60) or None, "id": r["id"]})
    else:
        await database.execute(
            """INSERT INTO host_checklists (lead_id, token, stations, ticks, updated_by)
               VALUES (:id, :t, CAST(:s AS JSONB), '{}'::jsonb, :by) ON CONFLICT (lead_id) DO NOTHING""",
            values={"id": lead_id, "t": secrets.token_urlsafe(18), "s": json.dumps(st), "by": _s(body.changed_by, 60) or None})
    return await admin_get(lead_id, x_admin_password)


async def _by_token(token: str):
    if not token or len(token) < 16 or len(token) > 64:
        return None
    return await database.fetch_one("SELECT * FROM host_checklists WHERE token = :t", values={"t": token})


@router.get("/host-checklist/{token}")
async def public_view(token: str):
    r = await _by_token(token)
    if not r:
        raise HTTPException(status_code=404, detail="This link is not valid.")
    if not r["opened_at"]:
        await database.execute("UPDATE host_checklists SET opened_at = NOW() WHERE id = :id", values={"id": r["id"]})
    lead = await database.fetch_one("SELECT child_names, child_ages, event_date, event_time, venue, status FROM leads WHERE lead_id = :id",
                                    values={"id": r["lead_id"]})
    if not lead or lead["status"] == "Cancelled":
        raise HTTPException(status_code=404, detail="This party is not on any more.")
    st, ticks = await live(r["lead_id"], _j(r["stations"], [])), _j(r["ticks"], {})
    child = (str(lead["child_names"] or "").split(",")[0] or "").strip().split(" ")[0].title()
    return {"title": (f"{child}'s party" if child else "Party") + f" · #{r['lead_id']}",
            "date": lead["event_date"].strftime("%a, %d %b") if lead["event_date"] else "",
            "time": lead["event_time"] or "", "venue": lead["venue"] or "",
            "stations": st, "ticks": ticks, "progress": _progress(st, ticks)}


@router.post("/host-checklist/{token}/tick")
async def public_tick(token: str, body: TickIn):
    r = await _by_token(token)
    if not r:
        raise HTTPException(status_code=404, detail="This link is not valid.")
    st = await live(r["lead_id"], _j(r["stations"], []))
    valid = {f"{s['key']}|{i}" for s in st for i in range(len(s["items"]))}
    if body.key not in valid:
        raise HTTPException(status_code=400, detail="Please refresh the page.")
    await database.execute(
        "UPDATE host_checklists SET ticks = jsonb_set(COALESCE(ticks, '{}'::jsonb), ARRAY[:k], CAST(:v AS JSONB)) WHERE id = :id",
        values={"k": body.key, "id": r["id"],
                "v": json.dumps({"done": bool(body.done), "by": _s(body.by, 40) or None,
                                 "at": datetime.now(IST).strftime("%I:%M %p"),
                                 "flag": bool(body.flag), "note": _s(body.note, 200) or None,
                                 "value": _s(body.value, 40) or None})})
    r = await _by_token(token)
    ticks = _j(r["ticks"], {})
    return {"ticks": ticks, "progress": _progress(st, ticks)}



# ─── floor plan picture (2027-01-01, per Shruti) ──────────────────────────
from fastapi import File, UploadFile
from fastapi.responses import Response


@router.post("/admin/host-checklist/{lead_id}/floor-plan")
async def upload_floor_plan(lead_id: int, file: UploadFile = File(...), x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    mime = (file.content_type or "").lower()
    if mime not in ("image/jpeg", "image/png", "image/webp"):
        raise HTTPException(400, "Upload the floor plan as a picture (JPG / PNG).")
    data = await file.read()
    if not data or len(data) > 15 * 1024 * 1024:
        raise HTTPException(400, "The picture must be under 15 MB.")
    r = await _row(lead_id)
    if not r:
        raise HTTPException(400, "Save the checklist first.")
    await database.execute("UPDATE host_checklists SET fp_data = :d, fp_mime = :m WHERE id = :id", values={"d": data, "m": mime, "id": r["id"]})
    return await admin_get(lead_id, x_admin_password)


@router.post("/admin/host-checklist/{lead_id}/floor-plan/remove")
async def remove_floor_plan(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    await database.execute("UPDATE host_checklists SET fp_data = NULL, fp_mime = NULL WHERE lead_id = :id", values={"id": lead_id})
    return await admin_get(lead_id, x_admin_password)


@router.get("/host-checklist/{token}/floor-plan")
async def floor_plan_img(token: str):
    r = await _by_token(token)
    if not r or r["fp_data"] is None:
        raise HTTPException(404, "No floor plan.")
    return Response(content=bytes(r["fp_data"]), media_type=r["fp_mime"] or "image/jpeg", headers={"Cache-Control": "private, max-age=300"})
