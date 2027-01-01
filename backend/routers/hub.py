"""
Team app home screen — 2026-12-21, per Shruti.

  "I find it difficult to access the web browser on phone ... for admin,
   upcoming bookings, sorted by event date, then show payment pending, then
   feedback pending."

GET /api/admin/hub -> the admin home screen of hub.html (the installable
"Wondershop Team" app): upcoming parties by date, payment pending, feedback
pending, plus counts for the attention badges. Admin login only for now
(sales / ops / decorator screens come later).
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Header, HTTPException

from database import database
from routers.admin import _require_admin

logger = logging.getLogger(__name__)
router = APIRouter()
IST = timezone(timedelta(hours=5, minutes=30))


def _f(v):
    try:
        return float(str(v).replace(",", "").replace("₹", "")) if v not in (None, "") else None
    except ValueError:
        return None


@router.get("/admin/hub")
async def admin_hub(x_admin_password: Optional[str] = Header(None)):
    if _require_admin(x_admin_password) != "admin":
        raise HTTPException(status_code=403, detail="Admins only.")
    from routers.admin import list_bookings
    res = await list_bookings(kind="booking", limit=5000, x_admin_password=x_admin_password)
    rows = res.get("rows") or []
    today = datetime.now(IST).date()
    ids = [r["lead_id"] for r in rows]
    extra = {}
    if ids:
        for r in await database.fetch_all(
                "SELECT lead_id, event_time, client_budget, order_advance, venue, city FROM leads WHERE lead_id = ANY(:ids)",
                values={"ids": ids}):
            extra[r["lead_id"]] = dict(r)
        adv = {r["lead_id"]: r["v"] for r in await database.fetch_all(
            "SELECT lead_id, customer_choice_override AS v FROM booking_field_overrides "
            "WHERE field_key = 'bill_advance' AND lead_id = ANY(:ids)", values={"ids": ids})}
    else:
        adv = {}
    # decor photos waiting for approval
    decor_wait = set()
    try:
        for r in await database.fetch_all(
                """SELECT DISTINCT c.lead_id FROM decor_job_cards c JOIN decor_job_photos p ON p.card_id = c.id
                   WHERE p.kind = 'done' AND c.approved_at IS NULL"""):
            decor_wait.add(r["lead_id"])
    except Exception:
        pass
    try:
        from event_naming import area_of
    except Exception:
        area_of = lambda v, c=None: ""

    def card(r):
        e = extra.get(r["lead_id"]) or {}
        grand = _f(e.get("client_budget"))
        a = _f(adv.get(r["lead_id"])) if r["lead_id"] in adv else _f(e.get("order_advance"))
        child = (str(r.get("child_names") or "").split(",")[0] or "").strip()
        return {"id": r["lead_id"], "parent": r.get("parent_name") or "", "child": child,
                "age": (str(r.get("child_ages") or "").split(",")[0] or "").strip(),
                "date": str(r.get("event_date") or "")[:10], "time": e.get("event_time") or "",
                "area": area_of(e.get("venue") or r.get("venue"), e.get("city")) or (r.get("venue") or "")[:40],
                "status": r.get("status") or "", "sales_lead": r.get("sales_lead") or "",
                "phone": r.get("phone") or "", "kids": r.get("kids_count"),
                "theme": r.get("theme") or "", "spy": bool(r.get("is_spy")),
                "tbc": int(r.get("tbc_pending") or 0), "decor_wait": r["lead_id"] in decor_wait,
                "total": grand, "advance": a, "balance": (round(grand - (a or 0)) if grand is not None else None)}

    live = [r for r in rows if r.get("status") != "Cancelled" and r.get("event_date")]
    upcoming = sorted([card(r) for r in live if str(r["event_date"])[:10] >= today.isoformat()], key=lambda c: (c["date"], c["time"]))
    pay = sorted([card(r) for r in live if r.get("status") == "Payment Pending"], key=lambda c: c["date"])
    fb = sorted([card(r) for r in live if r.get("status") == "Feedback Pending"], key=lambda c: c["date"], reverse=True)
    return {"today": today.isoformat(), "upcoming": upcoming, "payment_pending": pay, "feedback_pending": fb,
            "counts": {"decor_to_approve": len(decor_wait & {c["id"] for c in upcoming + pay + fb}),
                       "tbc": sum(1 for c in upcoming if c["tbc"])}}


# ─── Sales home (2026-12-21, per Shruti) ──────────────────────────────────
# "warm leads higher - first new leads, then leads whose follow-up is due
#  today or pending in the last 7 days and in a warm state, then repeat leads"
# Warm = Proposal Sent, Negotiations Ongoing, Followed up and did not respond.
WARM = {"Proposal Sent", "Negotiations Ongoing", "Followed up and did not respond"}
CLOSED = {"Not Interested", "DND", "Did not Enquire", "Cancelled"}


@router.get("/admin/hub/sales")
async def sales_hub(x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)   # admin or sales login
    from routers.sales_dashboard import _load, _call_dt, _aware, IST as _IST
    leads = await _load()
    today = datetime.now(IST).date()
    ts, wk = today.isoformat(), (today - timedelta(days=7)).isoformat()

    def last(d):
        lg = sorted(d["log"], key=lambda e: (_call_dt(e) or datetime.min.replace(tzinfo=_IST)))
        return lg[-1] if lg else {}

    def card(d, why=""):
        lc = last(d)
        lg = _aware(d.get("lead_generated_at") or d.get("created_on"))
        return {"id": d["lead_id"], "name": d.get("parent_name") or "", "phone": d.get("phone") or "",
                "status": d.get("status") or "New", "source": d.get("src") or d.get("lead_source") or "",
                "rep": d.get("rep") or "", "event_date": str(d.get("event_date") or "")[:10],
                "lead_day": d["lead_day"].isoformat() if d.get("lead_day") else "",
                "lead_at": lg.astimezone(IST).strftime("%d %b, %I:%M %p") if lg else "",
                "followup": str(lc.get("followup_at") or "")[:16], "last_call": str(lc.get("date") or "")[:10],
                "last_note": str(lc.get("remarks") or lc.get("disposition") or "")[:120], "calls": len(d["log"]),
                "budget": float(d["client_budget"]) if d.get("client_budget") else None, "why": why}

    open_ = [d for d in leads if not d["is_booking"] and (d.get("status") or "New") not in CLOSED]
    new = [d for d in open_ if (d.get("status") or "New") in ("New", "Unanswered") and not d["log"]]
    new.sort(key=lambda d: str(d.get("lead_generated_at") or d.get("created_on") or ""), reverse=True)
    seen = {d["lead_id"] for d in new}
    due = [d for d in open_ if d["lead_id"] not in seen and (d.get("status") or "") in WARM
           and wk <= str(last(d).get("followup_at") or "")[:10] <= ts]
    due.sort(key=lambda d: str(last(d).get("followup_at") or ""))
    seen |= {d["lead_id"] for d in due}
    repeat = [d for d in open_ if d["lead_id"] not in seen and (
        (d.get("status") or "") == "Re-engage later" or (d.get("lead_source") or "") in ("Repeat", "WSR Repeat"))
        and (not d.get("event_date") or str(d["event_date"])[:10] >= ts)]
    repeat.sort(key=lambda d: str(d.get("event_date") or "9999"))
    seen |= {d["lead_id"] for d in repeat}
    warm = [d for d in open_ if d["lead_id"] not in seen and (d.get("status") or "") in WARM]
    warm.sort(key=lambda d: str(last(d).get("followup_at") or "9999"))
    seen |= {d["lead_id"] for d in warm}
    other = [d for d in open_ if d["lead_id"] not in seen and (d.get("status") or "") not in ("Re-engage later",)]
    other.sort(key=lambda d: str(d.get("lead_generated_at") or d.get("created_on") or ""), reverse=True)
    return {"today": ts, "reps": ["Mitika", "Sidhant", "Shruti"],
            "new": [card(d) for d in new], "due": [card(d) for d in due],
            "repeat": [card(d) for d in repeat[:60]], "warm": [card(d) for d in warm],
            "other": [card(d) for d in other[:80]]}


# ─── Shilpa's ops home (2026-12-21, per Shruti) ───────────────────────────
# "create this for shilpa as well - where she can see the packing list and
#  spy clues links" — PIN login (set by an admin in the app's More tab; only
# its SHA-256 is stored, in app_flags as "ops_pin=<hash>").
import hashlib
import secrets as _secrets
from pydantic import BaseModel


class PinIn(BaseModel):
    pin: str = ""


def _pin_hash(pin: str) -> str:
    from config import settings
    return hashlib.sha256(f"{settings.SECRET_KEY}|ops|{pin.strip()}".encode()).hexdigest()[:40]


@router.post("/admin/ops-pin")
async def set_ops_pin(body: PinIn, x_admin_password: Optional[str] = Header(None)):
    if _require_admin(x_admin_password) != "admin":
        raise HTTPException(status_code=403, detail="Admins only.")
    pin = (body.pin or "").strip()
    if not pin.isdigit() or not (4 <= len(pin) <= 8):
        raise HTTPException(status_code=400, detail="Use a 4–8 digit PIN.")
    await database.execute("DELETE FROM app_flags WHERE key LIKE 'ops_pin=%'")
    await database.execute("INSERT INTO app_flags (key) VALUES (:k) ON CONFLICT DO NOTHING", values={"k": "ops_pin=" + _pin_hash(pin)})
    return {"ok": True}


async def _check_pin(pin: str):
    if not pin or not await database.fetch_one("SELECT key FROM app_flags WHERE key = :k", values={"k": "ops_pin=" + _pin_hash(pin)}):
        raise HTTPException(status_code=401, detail="Wrong PIN.")


@router.post("/ops-hub")
async def ops_hub(body: PinIn):
    await _check_pin(body.pin)
    from routers.spy_clues import link_state, SITE as SPY_SITE
    today = datetime.now(IST).date()
    since = today - timedelta(days=7)
    packs = []
    for r in await database.fetch_all(
            """SELECT l.id, l.title, ld.event_date AS ev, l.event_date AS ev_txt, l.event_time, l.venue, l.share_token, l.submitted_at,
                      (SELECT COUNT(*) FROM packaging_items i JOIN packaging_sections s ON i.section_id = s.id WHERE s.packaging_list_id = l.id) AS total,
                      (SELECT COUNT(*) FROM packaging_items i JOIN packaging_sections s ON i.section_id = s.id WHERE s.packaging_list_id = l.id AND i.checked) AS done
               FROM packaging_lists l LEFT JOIN leads ld ON ld.lead_id = l.lead_id
               ORDER BY ld.event_date DESC NULLS LAST, l.id DESC LIMIT 300""",   # packaging_lists.event_date is free text
            values={}):
        packs.append({"title": r["title"], "date": r["ev"].isoformat() if r["ev"] else "", "date_text": r["ev_txt"] or "",
                      "time": str(r["event_time"] or "")[:5], "venue": r["venue"] or "",
                      "done": r["done"] or 0, "total": r["total"] or 0, "submitted": bool(r["submitted_at"]),
                      "url": f"/pack.html?t={r['share_token']}"})
    spies = []
    for r in await database.fetch_all(
            """SELECT id, title, event_date, teams, stations, token, revoked, expires_at, progress
               FROM spy_clue_jobs ORDER BY event_date DESC NULLS LAST, id DESC LIMIT 150""",
            values={}):
        j = dict(r)
        st = link_state(j)
        prog = j.get("progress") or {}
        if isinstance(prog, str):
            import json as _json
            try:
                prog = _json.loads(prog)
            except ValueError:
                prog = {}
        spies.append({"id": j["id"], "title": j["title"], "date": j["event_date"].isoformat() if j["event_date"] else "",
                      "size": f"{j['teams']} teams × {j['stations']} stations", "state": st,
                      "done": sum(1 for v in prog.values() if v) if isinstance(prog, dict) else 0,
                      "total": j["teams"] * (j["stations"] + 1),
                      "url": f"{SPY_SITE}/spy-clues.html?t={j['token']}" if st == "live" else ""})
    return {"today": today.isoformat(), "packing": packs, "spy": spies, "hosts": await _host_lists(today)}


async def _host_lists(today) -> list:
    """Host checklists (2026-12-22, per Shruti — "move the host checklist in
    ops … a page the host can see"): every party from a week ago to 45 days
    ahead, with its checklist progress and the host's link once made."""
    import json as _json
    out = []
    for r in await database.fetch_all(
            """SELECT l.lead_id, l.child_names, l.parent_name, l.event_date, l.event_time, l.venue,
                      h.token, h.stations, h.ticks, h.opened_at
               FROM leads l LEFT JOIN host_checklists h ON h.lead_id = l.lead_id
               WHERE l.is_booking AND COALESCE(l.status, '') <> 'Cancelled'
                 AND l.event_date BETWEEN :a AND :b
               ORDER BY l.event_date, l.lead_id""",
            values={"a": today - timedelta(days=7), "b": today + timedelta(days=45)}):
        done = total = 0
        if r["token"]:
            st = r["stations"] if not isinstance(r["stations"], str) else _json.loads(r["stations"] or "[]")
            tk = r["ticks"] if not isinstance(r["ticks"], str) else _json.loads(r["ticks"] or "{}")
            total = sum(len(x.get("items") or []) for x in st or [])
            done = sum(1 for x in st or [] for i in range(len(x.get("items") or [])) if ((tk or {}).get(f"{x.get('key')}|{i}") or {}).get("done"))
        child = (str(r["child_names"] or "").split(",")[0] or "").strip().split(" ")[0].title()
        out.append({"lead_id": r["lead_id"], "title": (f"{child}'s party" if child else (r["parent_name"] or "Party")) + f" · #{r['lead_id']}",
                    "date": r["event_date"].isoformat(), "time": str(r["event_time"] or "")[:8], "venue": r["venue"] or "",
                    "made": bool(r["token"]), "opened": bool(r["opened_at"]), "done": done, "total": total,
                    "flags": (sum(1 for x in st or [] for i in range(len(x.get("items") or [])) if ((tk or {}).get(f"{x.get('key')}|{i}") or {}).get("flag")) if r["token"] else 0),
                    "url": f"/host-checklist.html?t={r['token']}" if r["token"] else ""})
    return out


async def _open_host(lead_id: int) -> dict:
    """The host's checklist link — made from the booking if it isn't yet."""
    import json as _json, secrets as _sec
    from config import settings
    from routers.host_checklists import build_default, clean
    r = await database.fetch_one("SELECT token FROM host_checklists WHERE lead_id = :id", values={"id": lead_id})
    if not r:
        ok = await database.fetch_one("SELECT 1 FROM leads WHERE lead_id = :id AND is_booking AND COALESCE(status,'') <> 'Cancelled'", values={"id": lead_id})
        if not ok:
            raise HTTPException(status_code=404, detail="That party isn't on.")
        st = clean(await build_default(lead_id, settings.ADMIN_PASSWORD))
        await database.execute(
            """INSERT INTO host_checklists (lead_id, token, stations, ticks, updated_by)
               VALUES (:id, :t, CAST(:s AS JSONB), '{}'::jsonb, 'Ops') ON CONFLICT (lead_id) DO NOTHING""",
            values={"id": lead_id, "t": _sec.token_urlsafe(18), "s": _json.dumps(st)})
        r = await database.fetch_one("SELECT token FROM host_checklists WHERE lead_id = :id", values={"id": lead_id})
    return {"url": f"/host-checklist.html?t={r['token']}"}


@router.post("/ops-hub/host/{lead_id}/open")
async def ops_open_host(lead_id: int, body: PinIn):
    await _check_pin(body.pin)
    return await _open_host(lead_id)


@router.get("/admin/hub/hosts")
async def admin_hosts(x_admin_password: Optional[str] = Header(None)):
    if _require_admin(x_admin_password) != "admin":
        raise HTTPException(status_code=403, detail="Admins only.")
    return {"today": datetime.now(IST).date().isoformat(), "hosts": await _host_lists(datetime.now(IST).date())}


@router.post("/admin/hub/hosts/{lead_id}/open")
async def admin_open_host(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    if _require_admin(x_admin_password) != "admin":
        raise HTTPException(status_code=403, detail="Admins only.")
    return await _open_host(lead_id)


@router.post("/ops-hub/spy/{job_id}/open")
async def ops_open_spy(job_id: int, body: PinIn):
    """A spy envelope link for Shilpa: reuses the live link, else makes one
    that lasts till the end of the day after the party (never a revoked one)."""
    await _check_pin(body.pin)
    from routers.spy_clues import _job, link_state, SITE as SPY_SITE
    job = await _job(job_id)
    if job.get("revoked"):
        raise HTTPException(status_code=403, detail="This link was turned off — please ask Shruti or Sid.")
    if link_state(job) != "live":
        now = datetime.now(timezone.utc)
        end = datetime.combine((job.get("event_date") or now.astimezone(IST).date()) + timedelta(days=1),
                               datetime.max.time().replace(microsecond=0), IST)
        if end <= now:
            raise HTTPException(status_code=400, detail="This party is over.")
        tok = job.get("token") or _secrets.token_urlsafe(24)
        await database.execute("UPDATE spy_clue_jobs SET token = :t, expires_at = :e, revoked = FALSE WHERE id = :id",
                               values={"t": tok, "e": end, "id": job_id})
        job = await _job(job_id)
    return {"url": f"{SPY_SITE}/spy-clues.html?t={job['token']}"}
