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
