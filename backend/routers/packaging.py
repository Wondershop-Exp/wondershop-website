"""
Packaging assist module (2026-09-08, per Shruti).

Digitizes the packing list she currently types per confirmed party and
sends over WhatsApp, with staff manually checking items off (she'd been
marking these by hand with ✅ inline in the WhatsApp text). See the
migration (020_packaging_module.sql) header for the full design rationale
— short version: these lists are bespoke per event (ad hoc headers,
numbered activity "stations", hand-written quantities/colours), so this is
a paste-and-parse digitization of Shruti's real format, not an
auto-composed-from-catalogue system. A reusable snippet library
(packaging_templates) lets recurring blocks get dropped in instead of
retyped.

Two very different trust models share this file:
  - /admin/packaging/... — team-only, same shared-password gate as the rest
    of admin.html (_require_admin, reused from routers.admin).
  - /pack/{share_token} — the staff-facing tablet endpoints. No login: the
    long random share_token IS the access control, same trust level as
    the WhatsApp link Shruti sends today. Never list/enumerate packaging
    lists from this side — only ever look one up by its exact token.

Quantities + remarks (2026-09-08, migration 021): each item can carry an
optional qty (set by whoever composes the list, shown as a badge) and a
free-text remark (left by staff from the tablet view — "didn't find this",
"packed something different"). Remarks are edited only via the dedicated
/pack/.../remark endpoint below; the admin composer shows them read-only
and they survive re-saves of the list content the same way checked state
does (matched by section header + item text in _write_sections).
"""
import json
import re
import logging
import secrets
from datetime import datetime, timedelta
from typing import Optional, List

from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

from database import database
from routers.admin import _require_admin
from routers.leads import _gmail_send, SITE_BASE_URL
from config import settings
from event_naming import event_name

router = APIRouter()
logger = logging.getLogger(__name__)

IST_OFFSET = timedelta(hours=5, minutes=30)


def _to_ist_str(dt) -> Optional[str]:
    if not dt:
        return None
    ist = dt + IST_OFFSET
    return ist.strftime("%d %b %Y, %I:%M %p") + " IST"


# ─── request/response models ──────────────────────────────────────────────

class TemplateIn(BaseModel):
    name: str
    category: str = "other"
    items: List[str] = []
    created_by: Optional[str] = None


class ItemIn(BaseModel):
    text: str
    checked: bool = False
    qty: Optional[int] = None


class SectionIn(BaseModel):
    header: str
    items: List[ItemIn] = []


class ListCreateIn(BaseModel):
    title: str
    lead_id: Optional[int] = None
    event_lead: Optional[str] = None
    event_date: Optional[str] = None
    event_time: Optional[str] = None
    venue: Optional[str] = None
    sections: List[SectionIn] = []
    created_by: Optional[str] = None


class ListMetaIn(BaseModel):
    title: Optional[str] = None
    event_lead: Optional[str] = None
    event_date: Optional[str] = None
    event_time: Optional[str] = None
    venue: Optional[str] = None
    lead_id: Optional[int] = None   # only fills in a list with no booking yet (2026-10-06)


class ListContentIn(BaseModel):
    sections: List[SectionIn] = []
    updated_by: Optional[str] = None


class CheckIn(BaseModel):
    checked: bool
    checked_by: Optional[str] = None


class RemarkIn(BaseModel):
    remark: str = ""
    remark_by: Optional[str] = None


class SubmitIn(BaseModel):
    submitted_by: str


# ─── templates (admin) ────────────────────────────────────────────────────

@router.get("/admin/packaging/templates")
async def list_templates(x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    rows = await database.fetch_all("SELECT * FROM packaging_templates ORDER BY category, name")
    out = []
    for r in rows:
        d = dict(r)
        items = d.get("items")
        d["items"] = json.loads(items) if isinstance(items, str) else (items or [])
        out.append(d)
    return {"templates": out}


@router.post("/admin/packaging/templates")
async def create_template(body: TemplateIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    if not body.name.strip():
        raise HTTPException(status_code=400, detail="Template name is required.")
    tid = await database.execute(
        """INSERT INTO packaging_templates (name, category, items, created_by)
           VALUES (:name, :category, :items, :created_by) RETURNING id""",
        values={"name": body.name.strip(), "category": body.category or "other",
                "items": json.dumps(body.items), "created_by": body.created_by},
    )
    return {"id": tid}


@router.put("/admin/packaging/templates/{template_id}")
async def update_template(template_id: int, body: TemplateIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    row = await database.fetch_one("SELECT id FROM packaging_templates WHERE id = :id", values={"id": template_id})
    if not row:
        raise HTTPException(status_code=404, detail="Template not found.")
    await database.execute(
        """UPDATE packaging_templates SET name = :name, category = :category,
           items = :items, updated_at = NOW() WHERE id = :id""",
        values={"id": template_id, "name": body.name.strip(), "category": body.category or "other",
                "items": json.dumps(body.items)},
    )
    return {"ok": True}


@router.delete("/admin/packaging/templates/{template_id}")
async def delete_template(template_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    await database.execute("DELETE FROM packaging_templates WHERE id = :id", values={"id": template_id})
    return {"ok": True}


# ─── lists (admin) ──────────────────────────────────────────────────────────

async def _full_list(list_id: int) -> Optional[dict]:
    lst = await database.fetch_one("SELECT * FROM packaging_lists WHERE id = :id", values={"id": list_id})
    if not lst:
        return None
    return await _hydrate(lst)


async def _hydrate(lst) -> dict:
    d = dict(lst)
    sections = await database.fetch_all(
        "SELECT * FROM packaging_sections WHERE packaging_list_id = :lid ORDER BY sort_order, id",
        values={"lid": d["id"]},
    )
    sec_out = []
    total = 0
    checked_count = 0
    for s in sections:
        items = await database.fetch_all(
            "SELECT * FROM packaging_items WHERE section_id = :sid ORDER BY sort_order, id",
            values={"sid": s["id"]},
        )
        item_dicts = []
        for it in items:
            idd = dict(it)
            idd["checked_at"] = _to_ist_str(idd.get("checked_at"))
            idd["remark_at"] = _to_ist_str(idd.get("remark_at"))
            item_dicts.append(idd)
            total += 1
            if idd["checked"]:
                checked_count += 1
        sec_out.append({"id": s["id"], "header": s["header"], "sort_order": s["sort_order"], "items": item_dicts})
    d["sections"] = sec_out
    d["created_at"] = _to_ist_str(d.get("created_at"))
    d["updated_at"] = _to_ist_str(d.get("updated_at"))
    d["submitted_at"] = _to_ist_str(d.get("submitted_at"))
    d["progress"] = {"checked": checked_count, "total": total}
    d["share_url"] = f"/pack.html?t={d['share_token']}"
    # Spy icards (2027-01-01): the packing team opens them from the list
    try:
        f = await database.fetch_one("SELECT filename, created_at FROM packaging_files WHERE list_id = :id AND kind = 'icards'", values={"id": d["id"]})
    except Exception:
        f = None
    if (d.get("icards_url") or "").strip():   # Google Drive link wins (2027-01-02)
        f = None
        d["icards"] = {"name": "Icards (Google Drive)", "at": "", "url": d["icards_url"].strip(), "drive": True}
    else:
      d["icards"] = ({"name": f["filename"], "at": _to_ist_str(f["created_at"]),
                      "url": f"{_API_BASE}/api/pack/{d['share_token']}/icards"}
                     if f else None)
    # Host folder (2027-01-01): docs to print for the host, welcome poster
    try:
        from routers.kit_docs import host_docs_for
        d["host_docs"] = await host_docs_for(d["id"], d["share_token"])
        from routers.kit_docs import folder_links
        _hf = [(it["id"], it["text"]) for sec in sec_out if "host" in (sec["header"] or "").lower() and "folder" in (sec["header"] or "").lower()
               for it in sec["items"]]
        d["item_links"] = {str(k): v for k, v in (await folder_links(d.get("lead_id"), d["id"], d["share_token"], _hf)).items()}
        if d.get("icards"):   # icards sit with the other Host folder links (2027-01-02)
            for _sec in sec_out:
                for _it in _sec["items"]:
                    if re.search(r"i\s*-?\s*cards?|id\s*cards?", _it["text"] or "", re.I):
                        d["item_links"][str(_it["id"])] = d["icards"]["url"]
                        d["icards_on_item"] = True
    except Exception:
        logger.exception("host folder links failed")
        d["host_docs"] = d.get("host_docs") or []
        d["item_links"] = {}
    # The booking's kids' ages / genders and kids count, read live from the
    # booking (2026-10-06, per Shruti — "age, gender and no. of kids to be
    # mentioned"); nothing extra stored on the list.
    d["party"] = None
    if d.get("lead_id"):
        b = await database.fetch_one(
            "SELECT child_names, child_ages, child_genders, kids_count, event_date, event_time, venue "
            "FROM leads WHERE lead_id = :id", values={"id": d["lead_id"]})
        if b:
            d["party"] = {k: (str(b[k]) if b[k] is not None else None) for k in
                          ("child_names", "child_ages", "child_genders", "kids_count", "event_date", "event_time", "venue")}
    return d


@router.get("/admin/packaging/lists")
async def list_packaging_lists(search: Optional[str] = None, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    if search:
        rows = await database.fetch_all(
            "SELECT * FROM packaging_lists WHERE title ILIKE :q ORDER BY created_at DESC LIMIT 100",
            values={"q": f"%{search}%"},
        )
    else:
        rows = await database.fetch_all("SELECT * FROM packaging_lists ORDER BY created_at DESC LIMIT 100")
    out = []
    for r in rows:
        d = dict(r)
        counts = await database.fetch_one(
            """SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE i.checked) AS checked
               FROM packaging_items i JOIN packaging_sections s ON i.section_id = s.id
               WHERE s.packaging_list_id = :lid""",
            values={"lid": d["id"]},
        )
        d["progress"] = {"checked": counts["checked"], "total": counts["total"]}
        d["created_at"] = _to_ist_str(d.get("created_at"))
        d["share_url"] = f"/pack.html?t={d['share_token']}"
        out.append(d)
    return {"lists": out}


def _kind(theme: str, acts: str) -> str:
    t, a = (theme or "").lower(), (acts or "").lower()
    hp = "harry" in t or "potter" in t or "hogwarts" in t
    spy = "spy" in a or "spy" in t
    return "hp-spy" if hp and spy else "hp" if hp else "spy" if spy else ""


@router.get("/admin/packaging/sources")
async def copy_sources(lead_id: Optional[int] = None, x_admin_password: Optional[str] = Header(None)):
    """Earlier packing lists to copy / refill from (2027-01-01, per Shruti):
    all of them, newest first; the ones matching this party's kind (spy,
    Harry Potter, Harry Potter spy) are flagged as suggested."""
    _require_admin(x_admin_password)
    want = ""
    if lead_id:
        r = await database.fetch_one("SELECT theme, " + _ACT_SQL + " AS acts FROM leads l WHERE lead_id = :id", values={"id": lead_id})
        if r:
            want = _kind(r["theme"], r["acts"])
    rows = await database.fetch_all(
        """SELECT p.id, p.title, p.lead_id, ld.event_date AS ev, p.event_date AS ev_txt, ld.theme, """ + _ACT_SQL.replace("l.", "ld.") + """ AS acts,
                  (SELECT COUNT(*) FROM packaging_items i JOIN packaging_sections s ON i.section_id = s.id WHERE s.packaging_list_id = p.id) AS n
           FROM packaging_lists p LEFT JOIN leads ld ON ld.lead_id = p.lead_id
           ORDER BY COALESCE(ld.event_date, p.created_at::date) DESC, p.id DESC LIMIT 1000""", values={})
    out = []
    for r in rows:
        if lead_id and r["lead_id"] == lead_id:
            continue
        k = _kind(f"{r['theme'] or ''} {r['title'] or ''}", f"{r['acts'] or ''} {r['title'] or ''}")
        out.append({"id": r["id"], "title": r["title"], "date": r["ev"].isoformat() if r["ev"] else (r["ev_txt"] or ""),
                    "theme": r["theme"] or "", "kind": k, "items": r["n"] or 0,
                    "match": bool(want) and (k == want or (want == "hp-spy" and k in ("hp", "spy")) or (k == "hp-spy" and want in ("hp", "spy")))})
    return {"kind": want, "lists": out}


# activities on the booking: the admin override if any, else the lead's own
_ACT_SQL = ("(COALESCE((SELECT o.customer_choice_override FROM booking_field_overrides o WHERE o.lead_id = l.lead_id "
            "AND o.field_key = 'svc_activities' LIMIT 1), '') || "
            "CASE WHEN EXISTS (SELECT 1 FROM spy_clue_jobs j WHERE j.lead_id = l.lead_id) THEN ' spy' ELSE '' END)")


@router.post("/admin/packaging/lists")
async def create_list(body: ListCreateIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    if not body.title.strip():
        raise HTTPException(status_code=400, detail="Title is required.")
    # One packing list per event (2026-11-16, per Shruti).
    if body.lead_id:
        dup = await list_for_booking(body.lead_id)
        if dup:
            raise HTTPException(status_code=409, detail=f"Booking #{body.lead_id} already has a packing list "
                                                        f"(\"{dup['title']}\") — open that one instead.")
    token = secrets.token_urlsafe(18)
    list_id = await database.execute(
        """INSERT INTO packaging_lists (lead_id, title, event_lead, event_date, event_time, venue, share_token, created_by)
           VALUES (:lead_id, :title, :event_lead, :event_date, :event_time, :venue, :token, :created_by) RETURNING id""",
        values={"lead_id": body.lead_id, "title": body.title.strip(), "event_lead": body.event_lead,
                "event_date": body.event_date, "event_time": body.event_time, "venue": body.venue,
                "token": token, "created_by": body.created_by},
    )
    await _write_sections(list_id, body.sections, merge=False)
    return await _full_list(list_id)


@router.get("/admin/packaging/lists/{list_id}")
async def get_list(list_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    d = await _full_list(list_id)
    if not d:
        raise HTTPException(status_code=404, detail="Packaging list not found.")
    return d


@router.put("/admin/packaging/lists/{list_id}/meta")
async def update_list_meta(list_id: int, body: ListMetaIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    row = await database.fetch_one("SELECT id, lead_id FROM packaging_lists WHERE id = :id", values={"id": list_id})
    if not row:
        raise HTTPException(status_code=404, detail="Packaging list not found.")
    sets, values = [], {"id": list_id}
    # The booking a list belongs to never changes once set; an older list
    # saved without one can be linked now.
    if body.lead_id and not row["lead_id"]:
        if not await database.fetch_one("SELECT 1 FROM leads WHERE lead_id = :l", values={"l": body.lead_id}):
            raise HTTPException(status_code=400, detail=f"No booking #{body.lead_id}.")
        dup = await list_for_booking(body.lead_id)
        if dup and dup["id"] != list_id:
            raise HTTPException(status_code=409, detail=f"Booking #{body.lead_id} already has a packing list "
                                                        f"(\"{dup['title']}\").")
        sets.append("lead_id = :lead_id"); values["lead_id"] = body.lead_id
    if body.title is not None:
        sets.append("title = :title"); values["title"] = body.title.strip()
    if body.event_lead is not None:
        sets.append("event_lead = :event_lead"); values["event_lead"] = body.event_lead
    if body.event_date is not None:
        sets.append("event_date = :event_date"); values["event_date"] = body.event_date
    if body.event_time is not None:
        sets.append("event_time = :event_time"); values["event_time"] = body.event_time
    if body.venue is not None:
        sets.append("venue = :venue"); values["venue"] = body.venue
    if sets:
        sets.append("updated_at = NOW()")
        await database.execute(f"UPDATE packaging_lists SET {', '.join(sets)} WHERE id = :id", values=values)
    return await _full_list(list_id)


# ─── one list per booking (2026-11-16, per Shruti) ──────────────────────────
# "1 event will have only 1 packing list. give packing list access from the
# booking page as well." The booking page asks /for-booking/{id}: the list if
# there is one (to open it), else the standard name for a new one
# ("Ishani F8 Ghatkopar", event_naming.py). The Slack packing bot
# (routers/slack_packing.py) uses get_or_create_for_booking + add_items.

BOOKING_COLS = ("lead_id, parent_name, child_names, child_ages, child_genders, kids_count, "
                "event_date, event_time, venue, city, status, is_booking")


async def list_for_booking(lead_id: int):
    return await database.fetch_one(
        "SELECT * FROM packaging_lists WHERE lead_id = :l ORDER BY id LIMIT 1", values={"l": lead_id})


def _pack_date(d) -> Optional[str]:
    # Same "12 Sep" style the composer uses (packaging.html fmtPackDate).
    return f"{d.day} {d.strftime('%b')}" if d else None


def _pack_time(t) -> Optional[str]:
    m = __import__("re").match(r"^\s*(\d{1,2}):(\d{2})", str(t or ""))
    if not m:
        return (str(t).strip() or None) if t else None
    h, mi = int(m.group(1)), int(m.group(2))
    ap = "am" if h < 12 else "pm"
    h = h % 12 or 12
    return f"{h}{'' if mi == 0 else ':%02d' % mi}{ap}"


async def _summary(lst) -> dict:
    counts = await database.fetch_one(
        """SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE i.checked) AS checked
           FROM packaging_items i JOIN packaging_sections s ON i.section_id = s.id
           WHERE s.packaging_list_id = :lid""", values={"lid": lst["id"]})
    return {"id": lst["id"], "title": lst["title"], "lead_id": lst["lead_id"],
            "share_url": f"/pack.html?t={lst['share_token']}",
            "submitted_at": _to_ist_str(lst["submitted_at"]), "submitted_by": lst["submitted_by"],
            "progress": {"checked": counts["checked"], "total": counts["total"]}}


@router.get("/admin/packaging/for-booking/{lead_id}")
async def packing_for_booking(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    b = await database.fetch_one(f"SELECT {BOOKING_COLS} FROM leads WHERE lead_id = :l", values={"l": lead_id})
    if not b:
        raise HTTPException(status_code=404, detail=f"No booking #{lead_id}.")
    lst = await list_for_booking(lead_id)
    return {"lead_id": lead_id, "suggested_title": event_name(b),
            "event_date": _pack_date(b["event_date"]), "event_time": _pack_time(b["event_time"]), "venue": b["venue"],
            "list": (await _summary(lst)) if lst else None}


async def rename_old_default_titles() -> int:
    """Lists made from the booking page before 2026-11-16 got the old default
    title "<parent>'s Party"; give those the standard name. A title someone
    typed themselves is left alone. Runs on startup (db_ensure.py); running
    it again changes nothing."""
    cols = ", ".join("l." + c.strip() for c in BOOKING_COLS.split(","))
    rows = await database.fetch_all(
        f"SELECT p.id AS list_id, p.title, {cols} FROM packaging_lists p JOIN leads l ON l.lead_id = p.lead_id "
        "WHERE p.title = COALESCE(l.parent_name, 'Booking #' || l.lead_id) || :suffix",
        values={"suffix": "'s Party"})
    n = 0
    for r in rows:
        name = event_name(r)
        if name and name != r["title"]:
            await database.execute("UPDATE packaging_lists SET title = :t WHERE id = :id", values={"t": name, "id": r["list_id"]})
            n += 1
    return n


async def get_or_create_for_booking(b, created_by: str):
    """(list row, created?) for booking row b."""
    lst = await list_for_booking(b["lead_id"])
    if lst:
        return lst, False
    try:
        lid = await database.execute(
            """INSERT INTO packaging_lists (lead_id, title, event_date, event_time, venue, share_token, created_by)
               VALUES (:lead_id, :title, :d, :t, :v, :token, :by) RETURNING id""",
            values={"lead_id": b["lead_id"], "title": event_name(b), "d": _pack_date(b["event_date"]),
                    "t": _pack_time(b["event_time"]), "v": b["venue"], "token": secrets.token_urlsafe(18),
                    "by": created_by})
    except Exception:
        # Someone created it at the same moment (unique index) — use theirs.
        lst = await list_for_booking(b["lead_id"])
        if lst:
            return lst, False
        raise
    return await database.fetch_one("SELECT * FROM packaging_lists WHERE id = :id", values={"id": lid}), True


def _norm(t: str) -> str:
    return __import__("re").sub(r"\s+", " ", (t or "").strip().lower())


async def add_items(list_id: int, sections: List[SectionIn], default_header: str = "Items") -> dict:
    """Adds items to a list without touching what's there. An item goes under
    the section with the same header (made if missing); with no header, under
    the default one. An item already on the list (anywhere) is skipped; a
    new qty on it updates the qty. Adding to a submitted list reopens it.
    Returns {"added": [...], "skipped": [...], "qty": [...]}."""
    secs = await database.fetch_all(
        "SELECT * FROM packaging_sections WHERE packaging_list_id = :lid ORDER BY sort_order, id", values={"lid": list_id})
    by_header = {_norm(s["header"]): dict(s) for s in secs}
    next_sec = (max([s["sort_order"] for s in secs]) + 1) if secs else 0
    existing = await database.fetch_all(
        """SELECT i.id, i.text, i.qty FROM packaging_items i JOIN packaging_sections s ON i.section_id = s.id
           WHERE s.packaging_list_id = :lid""", values={"lid": list_id})
    have = {_norm(i["text"]): dict(i) for i in existing}
    out = {"added": [], "skipped": [], "qty": []}
    for sec in sections:
        header = (sec.header or "").strip() or default_header
        for item in sec.items:
            text = (item.text or "").strip()
            if not text:
                continue
            old = have.get(_norm(text))
            if old:
                if item.qty and item.qty != old["qty"]:
                    await database.execute("UPDATE packaging_items SET qty = :q WHERE id = :id",
                                           values={"q": item.qty, "id": old["id"]})
                    out["qty"].append(f"{text} x{item.qty}")
                else:
                    out["skipped"].append(text)
                continue
            s = by_header.get(_norm(header))
            if not s:
                sid = await database.execute(
                    "INSERT INTO packaging_sections (packaging_list_id, header, sort_order) VALUES (:lid, :h, :o) RETURNING id",
                    values={"lid": list_id, "h": header[:255], "o": next_sec})
                s = {"id": sid, "header": header, "sort_order": next_sec}
                by_header[_norm(header)] = s
                next_sec += 1
            nxt = await database.fetch_one(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 AS o FROM packaging_items WHERE section_id = :sid",
                values={"sid": s["id"]})
            iid = await database.execute(
                "INSERT INTO packaging_items (section_id, text, sort_order, checked, qty) VALUES (:sid, :t, :o, FALSE, :q) RETURNING id",
                values={"sid": s["id"], "t": text, "o": nxt["o"], "q": item.qty})
            have[_norm(text)] = {"id": iid, "text": text, "qty": item.qty}
            out["added"].append(f"{text} x{item.qty}" if item.qty else text)
    if out["added"] or out["qty"]:
        await database.execute(
            "UPDATE packaging_lists SET updated_at = NOW(), submitted_at = NULL, submitted_by = NULL WHERE id = :id",
            values={"id": list_id})
    return out


async def remove_items(list_id: int, texts: List[str]) -> dict:
    """Removes items by name (exact, else the one item that contains it)."""
    out = {"removed": [], "not_found": []}
    for t in texts:
        rows = await database.fetch_all(
            """SELECT i.id, i.text FROM packaging_items i JOIN packaging_sections s ON i.section_id = s.id
               WHERE s.packaging_list_id = :lid""", values={"lid": list_id})
        exact = [r for r in rows if _norm(r["text"]) == _norm(t)]
        part = [r for r in rows if _norm(t) in _norm(r["text"])]
        hit = exact[0] if exact else (part[0] if len(part) == 1 else None)
        if not hit:
            out["not_found"].append(t + (f" (matches {len(part)} items — be more exact)" if len(part) > 1 else ""))
            continue
        await database.execute("DELETE FROM packaging_items WHERE id = :id", values={"id": hit["id"]})
        out["removed"].append(hit["text"])
    if out["removed"]:
        await database.execute(
            """DELETE FROM packaging_sections s WHERE s.packaging_list_id = :lid
               AND NOT EXISTS (SELECT 1 FROM packaging_items i WHERE i.section_id = s.id)""", values={"lid": list_id})
        await database.execute("UPDATE packaging_lists SET updated_at = NOW() WHERE id = :id", values={"id": list_id})
    return out


async def _write_sections(list_id: int, sections: List[SectionIn], merge: bool):
    """Replaces a list's whole section/item tree. When merge=True (editing
    an existing list, per PUT /lists/{id}/content below), carries over
    checked/checked_by/checked_at AND remark/remark_by/remark_at for any
    item whose text matches (case/whitespace-insensitive) an existing item
    under a section with the same header — so re-saving an edited list
    doesn't wipe out packing progress or staff notes already made on the
    unchanged items."""
    prior = {}
    if merge:
        existing_sections = await database.fetch_all(
            "SELECT * FROM packaging_sections WHERE packaging_list_id = :lid", values={"lid": list_id},
        )
        for s in existing_sections:
            items = await database.fetch_all(
                "SELECT * FROM packaging_items WHERE section_id = :sid", values={"sid": s["id"]},
            )
            key_header = (s["header"] or "").strip().lower()
            for it in items:
                key = (key_header, (it["text"] or "").strip().lower())
                prior[key] = {
                    "checked": it["checked"], "checked_by": it["checked_by"], "checked_at": it["checked_at"],
                    "remark": it["remark"], "remark_by": it["remark_by"], "remark_at": it["remark_at"],
                }
        await database.execute("DELETE FROM packaging_sections WHERE packaging_list_id = :lid", values={"lid": list_id})
    else:
        await database.execute("DELETE FROM packaging_sections WHERE packaging_list_id = :lid", values={"lid": list_id})

    for si, sec in enumerate(sections):
        header = (sec.header or "").strip() or "Items"
        sec_id = await database.execute(
            "INSERT INTO packaging_sections (packaging_list_id, header, sort_order) VALUES (:lid, :h, :o) RETURNING id",
            values={"lid": list_id, "h": header, "o": si},
        )
        key_header = header.lower()
        for ii, item in enumerate(sec.items):
            text = (item.text or "").strip()
            if not text:
                continue
            carry = prior.get((key_header, text.lower())) if merge else None
            checked = carry["checked"] if carry else item.checked
            checked_by = carry["checked_by"] if carry else None
            checked_at = carry["checked_at"] if carry else None
            remark = carry["remark"] if carry else None
            remark_by = carry["remark_by"] if carry else None
            remark_at = carry["remark_at"] if carry else None
            await database.execute(
                """INSERT INTO packaging_items
                   (section_id, text, sort_order, checked, checked_by, checked_at, qty, remark, remark_by, remark_at)
                   VALUES (:sid, :text, :o, :checked, :by, :at, :qty, :remark, :rby, :rat)""",
                values={"sid": sec_id, "text": text, "o": ii, "checked": checked, "by": checked_by, "at": checked_at,
                        "qty": item.qty, "remark": remark, "rby": remark_by, "rat": remark_at},
            )


@router.put("/admin/packaging/lists/{list_id}/content")
async def update_list_content(list_id: int, body: ListContentIn, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    row = await database.fetch_one("SELECT id FROM packaging_lists WHERE id = :id", values={"id": list_id})
    if not row:
        raise HTTPException(status_code=404, detail="Packaging list not found.")
    await _write_sections(list_id, body.sections, merge=True)
    await database.execute("UPDATE packaging_lists SET updated_at = NOW() WHERE id = :id", values={"id": list_id})
    return await _full_list(list_id)


@router.delete("/admin/packaging/lists/{list_id}")
async def delete_list(list_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    await database.execute("DELETE FROM packaging_lists WHERE id = :id", values={"id": list_id})
    return {"ok": True}


_API_BASE = "https://wondershop-website-production.up.railway.app"
_ICARD_TYPES = {"application/pdf", "image/jpeg", "image/png", "image/webp"}


class IcardsLinkIn(BaseModel):
    url: str = ""


@router.post("/admin/packaging/lists/{list_id}/icards-link")
async def icards_link(list_id: int, body: IcardsLinkIn, x_admin_password: Optional[str] = Header(None)):
    """Icards as a Google Drive link (2027-01-02, per Shruti) — set by the
    spy-party-icards agent (through the browser) or by hand. Blank clears it."""
    _require_admin(x_admin_password)
    u = (body.url or "").strip()
    if u and not re.match(r"^https://(drive|docs)\.google\.com/", u):
        raise HTTPException(status_code=400, detail="Paste the Google Drive link of the icards (drive.google.com/…).")
    await database.execute("UPDATE packaging_lists SET icards_url = :u WHERE id = :id", values={"u": u or None, "id": list_id})
    return await _full_list(list_id)


@router.post("/admin/packaging/lists/{list_id}/icards")
async def upload_icards(list_id: int, file: UploadFile = File(...), uploaded_by: Optional[str] = Form(None),
                        x_admin_password: Optional[str] = Header(None)):
    """Icards for a spy party's packing list — the preview picture or the PDF (up to 30 MB)."""
    _require_admin(x_admin_password)
    if not await database.fetch_one("SELECT id FROM packaging_lists WHERE id = :id", values={"id": list_id}):
        raise HTTPException(status_code=404, detail="Packaging list not found.")
    mime = (file.content_type or "").lower()
    if mime not in _ICARD_TYPES:
        raise HTTPException(status_code=400, detail="Upload the icards as a PDF or a picture (JPG / PNG).")
    data = await file.read()
    if not data or len(data) > 30 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="The file must be under 30 MB — the icards preview picture works best on phones.")
    await database.execute(
        """INSERT INTO packaging_files (list_id, kind, filename, mime, data, uploaded_by)
           VALUES (:l, 'icards', :n, :m, :d, :by)
           ON CONFLICT (list_id, kind) DO UPDATE SET filename = EXCLUDED.filename, mime = EXCLUDED.mime,
               data = EXCLUDED.data, uploaded_by = EXCLUDED.uploaded_by, created_at = NOW()""",
        values={"l": list_id, "n": (file.filename or "icards")[:200], "m": mime, "d": data, "by": (uploaded_by or "")[:80] or None})
    return await _full_list(list_id)


@router.delete("/admin/packaging/lists/{list_id}/icards")
async def delete_icards(list_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)
    await database.execute("DELETE FROM packaging_files WHERE list_id = :id AND kind = 'icards'", values={"id": list_id})
    return await _full_list(list_id)


@router.get("/pack/{share_token}/icards")
async def view_icards(share_token: str):
    r = await database.fetch_one(
        """SELECT f.data, f.mime, f.filename FROM packaging_files f JOIN packaging_lists l ON l.id = f.list_id
           WHERE l.share_token = :t AND f.kind = 'icards'""", values={"t": share_token})
    if not r:
        raise HTTPException(status_code=404, detail="No icards uploaded for this party yet.")
    name = (r["filename"] or "icards").replace('"', "")
    return Response(content=bytes(r["data"]), media_type=r["mime"],
                    headers={"Content-Disposition": f'inline; filename="{name}"', "Cache-Control": "private, max-age=300"})


# ─── staff tablet endpoints — token auth only, no admin password ──────────

@router.get("/pack/{share_token}")
async def get_pack_list(share_token: str):
    lst = await database.fetch_one("SELECT * FROM packaging_lists WHERE share_token = :t", values={"t": share_token})
    if not lst:
        raise HTTPException(status_code=404, detail="This packing list link isn't valid — check the link and try again.")
    return await _hydrate(lst)


@router.patch("/pack/{share_token}/items/{item_id}")
async def toggle_pack_item(share_token: str, item_id: int, body: CheckIn):
    lst = await database.fetch_one("SELECT * FROM packaging_lists WHERE share_token = :t", values={"t": share_token})
    if not lst:
        raise HTTPException(status_code=404, detail="This packing list link isn't valid.")
    item = await database.fetch_one(
        """SELECT i.* FROM packaging_items i JOIN packaging_sections s ON i.section_id = s.id
           WHERE i.id = :iid AND s.packaging_list_id = :lid""",
        values={"iid": item_id, "lid": lst["id"]},
    )
    if not item:
        raise HTTPException(status_code=404, detail="Item not found on this list.")
    await database.execute(
        """UPDATE packaging_items SET checked = :checked, checked_by = :by,
           checked_at = CASE WHEN :checked THEN NOW() ELSE NULL END WHERE id = :id""",
        values={"id": item_id, "checked": body.checked, "by": (body.checked_by or None)},
    )
    await database.execute("UPDATE packaging_lists SET updated_at = NOW() WHERE id = :id", values={"id": lst["id"]})
    return {"ok": True}


@router.patch("/pack/{share_token}/items/{item_id}/remark")
async def set_pack_item_remark(share_token: str, item_id: int, body: RemarkIn):
    lst = await database.fetch_one("SELECT * FROM packaging_lists WHERE share_token = :t", values={"t": share_token})
    if not lst:
        raise HTTPException(status_code=404, detail="This packing list link isn't valid.")
    item = await database.fetch_one(
        """SELECT i.* FROM packaging_items i JOIN packaging_sections s ON i.section_id = s.id
           WHERE i.id = :iid AND s.packaging_list_id = :lid""",
        values={"iid": item_id, "lid": lst["id"]},
    )
    if not item:
        raise HTTPException(status_code=404, detail="Item not found on this list.")
    remark = (body.remark or "").strip()
    await database.execute(
        """UPDATE packaging_items SET remark = :remark, remark_by = :by,
           remark_at = CASE WHEN :has_remark THEN NOW() ELSE NULL END WHERE id = :id""",
        values={
            "id": item_id,
            "remark": (remark or None),
            "by": (body.remark_by or None) if remark else None,
            "has_remark": bool(remark),
        },
    )
    await database.execute("UPDATE packaging_lists SET updated_at = NOW() WHERE id = :id", values={"id": lst["id"]})
    return {"ok": True}


# 2026-09-10, per Shruti — "once the checklist is done, give a submit
# button. ask for a confirmation that all materials has been packed in
# suitcases and ready to load? on submit, inform Shruti on whatsapp" —
# then, same day: "let's do email for now instead of whatsapp" (WhatsApp
# needs a Meta-approved AiSensy template first; email needs nothing new —
# reuses the same Gmail credentials + EMAIL_TEAM every other notification
# in this app already sends through). Swapping back to WhatsApp later is a
# small change: see _send_whatsapp()'s AiSensy setup steps in leads.py.
async def _notify_packing_submitted(lst_id: int, title: str, share_token: str, submitted_by: str, submitted_at_ist: Optional[str],
                                     event_date: Optional[str] = None, event_time: Optional[str] = None, venue: Optional[str] = None) -> None:
    if not settings.GMAIL_CLIENT_ID:
        logger.warning(f"Packing list #{lst_id}: GMAIL credentials not configured — skipping submit email")
        return
    try:
        list_title = title or "Packing list"
        link = f"{SITE_BASE_URL}/pack.html?t={share_token}"
        # "Ready to load — sg's Party, 12Sep 11am Andheri" — date/time/venue
        # are each optional (a list may not have them filled in yet), so the
        # trailing ", ..." bit is only added when at least one is present.
        detail_bits = [b for b in [event_date, event_time, venue] if b and b.strip()]
        detail_suffix = f", {' '.join(b.strip() for b in detail_bits)}" if detail_bits else ""
        subject = f"Ready to load — {list_title}{detail_suffix}"
        body = f"""{list_title} has been fully packed and is ready to load.

Packed by : {submitted_by}
Submitted : {submitted_at_ist or 'just now'}

View the checklist: {link}

— Wondershop Packing List
"""
        html_body = (
            f'<div style="font-family:sans-serif;font-size:15px;color:#191919;line-height:1.6">'
            f'<p style="font-size:17px;font-weight:700;margin:0 0 14px">✅ {list_title} is ready to load</p>'
            f'<p style="margin:0 0 6px"><strong>Packed by:</strong> {submitted_by}</p>'
            f'<p style="margin:0 0 18px"><strong>Submitted:</strong> {submitted_at_ist or "just now"}</p>'
            f'<p style="margin:0"><a href="{link}" style="color:#E65A96">View the checklist</a></p>'
            f'</div>'
        )
        await _gmail_send(to_email=settings.EMAIL_TEAM, subject=subject, body=body, html_body=html_body)
        logger.info(f"Packing list #{lst_id}: submit email sent to {settings.EMAIL_TEAM}")
    except Exception as exc:
        logger.error(f"Packing list #{lst_id}: submit email failed — {exc}")


@router.post("/pack/{share_token}/submit")
async def submit_pack_list(share_token: str, body: SubmitIn):
    lst = await database.fetch_one("SELECT * FROM packaging_lists WHERE share_token = :t", values={"t": share_token})
    if not lst:
        raise HTTPException(status_code=404, detail="This packing list link isn't valid.")

    # Idempotent: a second submit (double-tap, or a teammate opening the
    # same link after someone already submitted) just returns the existing
    # state — never sends a second WhatsApp alert.
    if lst["submitted_at"]:
        return await _hydrate(lst)

    # Re-check server-side that every item is actually checked — never
    # trust the client's own progress number for something that fires an
    # outbound WhatsApp message.
    counts = await database.fetch_one(
        """SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE checked) AS done
           FROM packaging_items i JOIN packaging_sections s ON i.section_id = s.id
           WHERE s.packaging_list_id = :lid""",
        values={"lid": lst["id"]},
    )
    if not counts or not counts["total"] or counts["done"] < counts["total"]:
        raise HTTPException(status_code=400, detail="Not every item is checked off yet.")

    by = (body.submitted_by or "").strip() or "Staff"
    await database.execute(
        "UPDATE packaging_lists SET submitted_at = NOW(), submitted_by = :by, updated_at = NOW() WHERE id = :id",
        values={"id": lst["id"], "by": by},
    )
    updated = await database.fetch_one("SELECT * FROM packaging_lists WHERE id = :id", values={"id": lst["id"]})
    result = await _hydrate(updated)
    await _notify_packing_submitted(lst["id"], updated["title"], updated["share_token"], by, result.get("submitted_at"),
                                     event_date=updated["event_date"], event_time=updated["event_time"], venue=updated["venue"])
    return result
