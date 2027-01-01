"""
Host app — 2027-01-01, per Shruti: "for host, let's make an app. for the
parties they are assigned to, they should first see a list, then options":
checklist, storyline, quiz on theme, script, training link, games (Guess in
10…), event brief, sorting hat if applicable.

Login = the person's training code (6 digits, training_codes). Their parties =
every booking where their name is on Partners & expenses (event_team), from a
week ago onwards. Storyline / quiz / script / games come from the theme's
training module (training_modules, e.g. "harry-potter"): the tiles open the
matching section of training-module.html (step 2 adds per-theme content for
other themes).

  POST /api/host-app/parties        {code}          -> name, parties
  POST /api/host-app/party/{id}     {code}          -> one party: brief + tiles
"""
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from database import database
from routers.training_portal import _check_code

logger = logging.getLogger(__name__)
router = APIRouter()
IST = timezone(timedelta(hours=5, minutes=30))
SITE = "https://www.wondershopexperiences.com"


class CodeIn(BaseModel):
    code: str


def _j(v, d):
    if v is None:
        return d
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return d


def _norm(s: str) -> str:
    return re.sub(r"[^a-z ]", "", (s or "").lower()).replace("host ", "").strip()


def _is_me(partner: str, me: str) -> bool:
    a, b = _norm(partner), _norm(me)
    if not a or not b:
        return False
    return a == b or a.split()[0] == b.split()[0] and (len(a.split()) == 1 or len(b.split()) == 1)


async def _my_parties(me: str) -> list:
    today = datetime.now(IST).date()
    rows = await database.fetch_all(
        """SELECT t.lead_id, t.person_name, t.role, t.assigned_to, l.child_names, l.child_ages, l.child_genders,
                  l.event_date, l.event_time, l.venue, l.theme, l.kids_count, l.status
           FROM event_team t JOIN leads l ON l.lead_id = t.lead_id
           WHERE l.is_booking AND COALESCE(l.status, '') <> 'Cancelled' AND l.event_date >= :d
           ORDER BY l.event_date, l.lead_id""", values={"d": today - timedelta(days=7)})
    out = {}
    for r in rows:
        if not _is_me(r["person_name"], me):
            continue
        p = out.setdefault(r["lead_id"], {
            "lead_id": r["lead_id"], "child": (str(r["child_names"] or "").split(",")[0] or "").strip().split(" ")[0].title(),
            "age": (str(r["child_ages"] or "").split(",")[0] or "").strip(), "date": r["event_date"].isoformat(),
            "time": r["event_time"] or "", "venue": r["venue"] or "", "theme": r["theme"] or "", "kids": r["kids_count"],
            "roles": []})
        p["roles"].append(" — ".join(x for x in [r["role"] or "", r["assigned_to"] or ""] if x))
    return list(out.values())


async def _allowed(request: Request, code: str) -> dict:
    """Party app access (2027-01-01, per Shruti — "majorly host, and we don't
    want to give this access to all volunteers for now"): host and staff
    codes, or a volunteer code that has "party-kit" (or all guides) ticked."""
    p = await _check_code(request, code)
    mods = _j(p.get("modules"), [])
    if p["role"] in ("host", "staff") or "party-kit" in mods or "*" in mods:
        return p
    raise HTTPException(403, "The Party app is only for hosts for now. Ask the Wondershop team if you need it.")


@router.post("/host-app/parties")
async def parties(body: CodeIn, request: Request):
    p = await _allowed(request, body.code)
    return {"name": p["person_name"], "today": datetime.now(IST).date().isoformat(), "parties": await _my_parties(p["person_name"])}


def _module_for(theme: str, acts: str) -> Optional[str]:
    t = f"{theme} {acts}".lower()
    if re.search(r"harry|potter|hogwarts", t):
        return "harry-potter"
    if "spy" in t:
        return "spy"
    return None


def _find(sections: list, *words) -> Optional[dict]:
    for s in sections:
        title = (s.get("title") or "").lower()
        if any(w in title for w in words):
            return {"id": s.get("id"), "title": s.get("title")}
    return None


@router.post("/host-app/party/{lead_id}")
async def party(lead_id: int, body: CodeIn, request: Request):
    p = await _allowed(request, body.code)
    mine = [x for x in await _my_parties(p["person_name"]) if x["lead_id"] == lead_id]
    if not mine:
        raise HTTPException(403, "You're not on this party's team. Ask the Wondershop team if that's wrong.")
    x = mine[0]

    from config import settings
    from routers.admin import get_booking_detail
    d = await get_booking_detail(lead_id, settings.ADMIN_PASSWORD)
    f = {y["field_key"]: y for s in d.get("sections") or [] for y in s.get("fields") or []}

    def val(k):
        y = f.get(k) or {}
        if y.get("removed"):
            return ""
        v = y.get("assigned_value") if y.get("is_direct_write") and y.get("assigned_value") else y.get("customer_choice")
        return str(v or "").strip()

    # Team & stations (names + phones), no amounts
    from routers.event_team import team_rows
    phones = {}
    try:
        for vr in await database.fetch_all(
                "SELECT name, primary_contact_name, primary_mobile, alternate_mobile FROM vendor_master", values={}):
            ph = vr["primary_mobile"] or vr["alternate_mobile"]
            if ph and ph != "1111111111":
                for k in (vr["name"], vr["primary_contact_name"]):
                    if k:
                        phones.setdefault(k.strip().lower(), ph)
    except Exception:
        pass
    team = [{"name": r["partner"], "role": r["category"] or "", "details": r["details"] or "",
             "phone": phones.get((r["partner"] or "").strip().lower(), "")}
            for r in await team_rows(lead_id) if (r.get("partner") or "").strip()]

    # Checklist link (made from the booking if not yet)
    from routers.hub import _open_host
    try:
        chk = (await _open_host(lead_id))["url"]
    except Exception:
        chk = ""

    # Theme content from the training module
    mod_key = _module_for(val("theme") or x["theme"], val("svc_activities"))
    mod = None
    if mod_key:
        m = await database.fetch_one("SELECT key, title, content FROM training_modules WHERE key = :k", values={"k": mod_key})
        if m:
            mod = {"key": m["key"], "title": m["title"], "sections": [{"id": s.get("id"), "title": s.get("title")}
                                                                      for s in (_j(m["content"], {}) or {}).get("sections", [])]}
    secs = mod["sections"] if mod else []
    link = lambda s: (f"{SITE}/training-module.html?m={mod['key']}#s-{s['id']}" if (mod and s) else "")
    tiles = {
        "storyline": link(_find(secs, "story", "plot", "mission")),
        "quiz": link(_find(secs, "quiz", "trivia")),
        "script": link(_find(secs, "script")),
        "games": link(_find(secs, "guess", "game")),
        "training": f"{SITE}/training-module.html?m={mod['key']}" if mod else f"{SITE}/training.html",
    }

    # Sorting hat (Harry Potter parties with one set up)
    sh = None
    try:
        r = await database.fetch_one("SELECT code FROM sorting_hat_events WHERE lead_id = :id", values={"id": lead_id})
        if r:
            sh = f"{SITE}/tools/sorting-hat-3ce877ff/?code={r['code']}"
    except Exception:
        pass

    # Host content (2027-01-01): the theme's, plus this party's extras
    from routers.theme_content import match_theme, party_content
    th = await match_theme(lead_id)
    pc = (await party_content(lead_id))["content"]
    from routers.theme_content import theme_full
    tc = await theme_full(th)
    from routers.theme_content import fill_names
    _fill = await fill_names(lead_id)
    content = {
        "storyline": "\n\n".join(x for x in [tc.get("storyline", ""), pc.get("storyline", "")] if x),
        "script": "\n\n".join(x for x in [tc.get("script", ""), pc.get("script", "")] if x),
        "quiz": (tc.get("quiz") or []) + (pc.get("quiz") or []),
        "games": (tc.get("games") or []) + (pc.get("games") or []),
    }

    content = _fill(content)
    return {
        "content": content, "host_brief": pc.get("brief", ""), "content_theme": (th or {}).get("title"),
        "lead_id": lead_id, "title": (f"{x['child']}'s party" if x["child"] else "Party") + f" · #{lead_id}",
        "my_roles": x["roles"], "theme": val("theme") or x["theme"],
        "brief": {
            "date": x["date"], "time": val("event_time"), "venue": val("venue"), "maps": val("venue_maps_link"),
            "kids": val("kids_count"), "child": val("child_names"), "age": val("child_ages"), "gender": val("child_genders"),
            "activities": val("svc_activities"), "decor": val("svc_decor"),
            "handover": val("venue_handover_time"), "packup": val("packup_time"),
            "strict": val("packup_strict").lower() in ("yes", "true", "1"),
            "entry": val("child_entry"), "notes": val("notes_special_instructions"), "changes": val("notes_changes_updates"),
            "team": team,
        },
        "checklist": (SITE + chk) if chk.startswith("/") else chk,
        "tiles": tiles, "module": mod["title"] if mod else None, "sorting_hat": sh,
    }
