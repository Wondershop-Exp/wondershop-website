"""
Finance dashboard API (2026-10-14, per Shruti).

Backs finance.html: P&L, EBITDA, cash flow, event GM%, revenue per FTE.
  GET    /api/admin/finance/costs              all hand-entered costs
  POST   /api/admin/finance/costs              add one
  DELETE /api/admin/finance/costs/{id}         remove one
  POST   /api/admin/finance/costs/{id}/paid    change payment mode (Pending = unpaid)
  GET    /api/admin/finance/snapshot           latest MIS summary (months + events)
  PUT    /api/admin/finance/snapshot           replace it (after uploading a new MIS .xlsx)

ADMIN password only. security.py already blocks the sales login from any
/api/admin path not in SALES_ALLOWED; _admin_only() below double-checks so a
future edit to that list can't open finance up by accident.
"""
import json
from datetime import date
import re
from typing import Optional

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from database import database
from routers.admin import _require_admin

router = APIRouter()


# ─── Live booking figures, shared (2026-10-28) ───────────────────────────────
# The booking page prices Grand Total live (routers.admin.get_booking_detail ->
# booking_pricing.compute_billing); leads.client_budget can be stale. Finance,
# the Sales Dashboard and the daily Slack report all use THIS so they agree.
import time as _time
_live_cache: dict = {}


def _money(v) -> float:
    try:
        return float(str(v).replace(",", "").replace("₹", "").strip()) if v not in (None, "") else 0.0
    except ValueError:
        return 0.0


async def live_booking_figures(lead_id: int) -> dict:
    """{'grand_total', 'advance', 'final_payment', 'paid_mode'} as the booking page shows them (cached 5 min)."""
    hit = _live_cache.get(lead_id)
    if hit and _time.time() - hit[0] < 300:
        return hit[1]
    from config import settings
    from routers.admin import get_booking_detail
    d = await get_booking_detail(lead_id, settings.ADMIN_PASSWORD)
    secs = d.get("sections") or []
    fl = {x["field_key"]: x for sec in secs for x in (sec.get("fields") or [])} if isinstance(secs, list) \
        else {x["field_key"]: x for xs in secs.values() for x in xs}

    def val(k):
        x = fl.get(k) or {}
        return None if x.get("removed") else x.get("customer_choice")
    out = {"grand_total": _money(val("bill_grand_total")), "advance": _money(val("bill_advance")),
           "final_payment": _money(val("event_payment_confirmed_amount")), "paid_mode": val("event_payment_confirmed_mode")}
    _live_cache[lead_id] = (_time.time(), out)
    return out


async def live_grand_total(lead_id: int, fallback: float = 0.0) -> float:
    try:
        return (await live_booking_figures(lead_id))["grand_total"]
    except Exception:
        return fallback

PAID_VIA = ["Pending", "Gpay", "Cash", "Bank transfer", "UPI (other)", "Card"]   # same as event_team
# "owner" = money put in by the co-founders/owners (2026-10-28): not a cost - shown
# under Financing in the cash flow, never in the P&L.
CATEGORIES = {"man", "rent", "elec", "wifi", "tech", "mkt", "shopx", "other", "owner", "income"}   # "income" = other income (referral fees...) 2026-12-07; "tech" 2026-11-22; "sample" removed 2026-11-30 (now under Other, migration 094)
START_YM = "202610"   # finance tracking starts Oct 2026 (per Shruti)


def _admin_only(pw: Optional[str]):
    if _require_admin(pw) != "admin":
        raise HTTPException(status_code=403, detail="Finance is available to the admin login only.")


# 2026-10-16 — marketing costs carry a lead source (Finance = single source of
# truth for the Sales Dashboard's spend). Default from an obvious partner.
LEAD_SOURCE_RULES = [(r"facebook|instagram|meta|aisensy", "Instagram"), (r"google", "Google"),
                     (r"wonderfest", "Wonderfest Feb 2026"), (r"rotary", "Powai Rotary Christmas Stall 2025")]


def default_lead_source(partner: Optional[str]) -> Optional[str]:
    for rx, src in LEAD_SOURCE_RULES:
        if partner and re.search(rx, partner, re.I):
            return src
    return None


class CostIn(BaseModel):
    ym: Optional[str] = Field(None, min_length=6, max_length=6)
    spent_on: Optional[str] = None          # YYYY-MM-DD (2026-10-16); ym is derived from it
    lead_source: Optional[str] = Field(None, max_length=100)
    paid: Optional[bool] = None             # older page versions sent a tick instead of paid_via
    category: str
    description: Optional[str] = Field(None, max_length=300)
    amount: float = Field(..., gt=0, lt=1e9)
    paid_via: str = "Pending"
    partner: Optional[str] = Field(None, max_length=200)
    reimbursed_to: Optional[str] = Field(None, max_length=200)   # 2026-12-18; blank = partner
    by: Optional[str] = Field(None, max_length=100)


class SnapshotIn(BaseModel):
    data: dict
    source_name: Optional[str] = Field(None, max_length=300)
    by: Optional[str] = Field(None, max_length=100)


@router.get("/finance/costs")
async def list_costs(x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    rows = await database.fetch_all(
        "SELECT id, ym, spent_on, category, partner, COALESCE(reimbursed_to, partner) AS reimbursed_to, lead_source, description, amount, paid, COALESCE(paid_via, CASE WHEN paid THEN 'Paid' ELSE 'Pending' END) AS paid_via, created_by, created_on "
        "FROM finance_costs ORDER BY COALESCE(spent_on, to_date(ym || '01', 'YYYYMMDD')) DESC, id DESC")
    return [{**dict(r), "amount": float(r["amount"]), "created_on": r["created_on"].isoformat(),
             "spent_on": r["spent_on"].isoformat() if r["spent_on"] else None} for r in rows]


@router.post("/finance/costs")
async def add_cost(body: CostIn, x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    spent_on = None
    if body.spent_on:
        try:
            spent_on = date.fromisoformat(body.spent_on[:10])
        except ValueError:
            raise HTTPException(status_code=400, detail="Date must be YYYY-MM-DD.")
        body.ym = spent_on.strftime("%Y%m")
    elif body.ym and re.fullmatch(r"20\d{2}(0[1-9]|1[0-2])", body.ym):
        spent_on = date(int(body.ym[:4]), int(body.ym[4:]), 1)
    if body.paid is not None and body.paid_via == "Pending" and body.paid:
        body.paid_via = "Bank transfer"
    if not body.ym or not re.fullmatch(r"20\d{2}(0[1-9]|1[0-2])", body.ym) or body.ym < START_YM:
        raise HTTPException(status_code=400, detail="Month must be Oct 2026 or later.")
    if body.category not in CATEGORIES:
        raise HTTPException(status_code=400, detail="Unknown category.")
    if body.paid_via not in PAID_VIA:
        raise HTTPException(status_code=400, detail="Unknown payment mode.")
    # 2026-12-20: make sure the Reimbursed to column exists (migration 101) and turn any
    # database error into a readable message - an unhandled 500 reaches the page
    # without CORS headers, so the browser only says "Failed to fetch".
    try:
        await database.execute("ALTER TABLE finance_costs ADD COLUMN IF NOT EXISTS reimbursed_to VARCHAR(200)")
    except Exception:
        pass
    try:
        new_id = await _insert_cost(body, spent_on)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not save the cost: {exc}")
    return {"id": new_id}


async def _insert_cost(body, spent_on):
    return await database.execute(
        "INSERT INTO finance_costs (ym, spent_on, category, partner, reimbursed_to, lead_source, description, amount, paid, paid_via, created_by) "
        "VALUES (:ym, :so, :c, :pt, :rt, :ls, :d, :a, :p, :pv, :by) RETURNING id",
        {"ym": body.ym, "so": spent_on,
         "ls": ((body.lead_source or "").strip() or default_lead_source(body.partner)) if body.category == "mkt" else None,
         "c": body.category, "pt": (body.partner or "").strip() or None,
         "rt": (body.reimbursed_to or "").strip() or (body.partner or "").strip() or None, "d": (body.description or "").strip() or None,
         "a": body.amount, "p": body.paid_via != "Pending", "pv": body.paid_via, "by": (body.by or "").strip() or None})


@router.put("/finance/costs/{cost_id}")
async def update_cost(cost_id: int, body: CostIn, x_admin_password: Optional[str] = Header(None)):
    """+ Other costs (2026-12-26): edit every field of a cost. Same rules as adding one."""
    _admin_only(x_admin_password)
    try:
        spent_on = date.fromisoformat((body.spent_on or "")[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="Date must be YYYY-MM-DD.")
    ym = spent_on.strftime("%Y%m")
    if ym < START_YM:
        raise HTTPException(status_code=400, detail="Month must be Oct 2026 or later.")
    if body.category not in CATEGORIES:
        raise HTTPException(status_code=400, detail="Unknown category.")
    if body.paid_via not in PAID_VIA:
        raise HTTPException(status_code=400, detail="Unknown payment mode.")
    partner = (body.partner or "").strip() or None
    try:
        await database.execute(
            """UPDATE finance_costs SET ym = :ym, spent_on = :so, category = :c, partner = :pt, reimbursed_to = :rt,
                   lead_source = :ls, description = :d, amount = :a, paid = :p, paid_via = :pv WHERE id = :id""",
            {"ym": ym, "so": spent_on, "c": body.category, "pt": partner,
             "rt": (body.reimbursed_to or "").strip() or partner,
             "ls": ((body.lead_source or "").strip() or default_lead_source(body.partner)) if body.category == "mkt" else None,
             "d": (body.description or "").strip() or None, "a": body.amount,
             "p": body.paid_via != "Pending", "pv": body.paid_via, "id": cost_id})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not save the cost: {exc}")
    return {"ok": True}


@router.delete("/finance/costs/{cost_id}")
async def delete_cost(cost_id: int, x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    await database.execute("DELETE FROM finance_costs WHERE id = :id", {"id": cost_id})
    return {"ok": True}


@router.get("/finance/snapshot")
async def get_snapshot(x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    r = await database.fetch_one("SELECT data, source_name, updated_by, updated_on FROM finance_snapshot WHERE id = 1")
    if not r:
        return {"data": None}
    data = r["data"]
    if isinstance(data, str):
        data = json.loads(data)
    return {"data": data, "source_name": r["source_name"], "updated_by": r["updated_by"],
            "updated_on": r["updated_on"].isoformat()}


@router.put("/finance/snapshot")
async def put_snapshot(body: SnapshotIn, x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    await database.execute(
        "INSERT INTO finance_snapshot (id, data, source_name, updated_by, updated_on) "
        "VALUES (1, CAST(:d AS JSONB), :s, :by, now()) "
        "ON CONFLICT (id) DO UPDATE SET data = EXCLUDED.data, source_name = EXCLUDED.source_name, "
        "updated_by = EXCLUDED.updated_by, updated_on = now()",
        {"d": json.dumps(body.data), "s": body.source_name, "by": (body.by or "").strip() or None})
    return {"ok": True}


@router.get("/finance/bookings")
async def finance_bookings(x_admin_password: Optional[str] = Header(None)):
    """Birthday bookings (Oct 2026 on, not cancelled) with the SAME figures the
    booking page shows: live Grand Total, client paid = Advance Paid + Event
    Payment Confirmed, costs = every row of Partners & Expenses (event_team),
    plus the lead source (for the ROI tab)."""
    _admin_only(x_admin_password)
    from routers.event_team import team_rows
    from routers.sales_dashboard import _src
    rows_ = await database.fetch_all(
        "SELECT lead_id, parent_name, child_names, event_date, lead_source, lead_origin FROM leads "
        "WHERE is_booking = TRUE AND status != 'Cancelled' AND event_date >= :start ORDER BY event_date DESC",
        values={"start": date(int(START_YM[:4]), int(START_YM[4:]), 1)})
    out = []
    for lead in rows_:
        lid = lead["lead_id"]
        fig = await live_booking_figures(lid)
        rows = await team_rows(lid)
        cost = sum(x["amount"] or 0 for x in rows)
        unpaid = sum(x["amount"] or 0 for x in rows if (x.get("paid_via") or "Pending") == "Pending" and not x.get("paid"))
        ev = lead["event_date"]
        out.append({
            "lead_id": lid, "parent": lead["parent_name"], "child": lead["child_names"],
            "lead_source": _src(dict(lead)),
            "date": ev.isoformat() if ev else None, "ym": ev.strftime("%Y%m") if ev else None,
            "revenue": fig["grand_total"],
            "advance": fig["advance"], "final_payment": fig["final_payment"], "paid_amount": fig["advance"] + fig["final_payment"],
            "paid_mode": fig["paid_mode"],
            "cost": round(cost, 2), "cost_unpaid": round(unpaid, 2), "cost_lines": len(rows),
            "costs": [{"partner": x["partner"], "category": x["category"], "amount": x["amount"], "paid_via": x["paid_via"]} for x in rows],
        })
    return out


@router.get("/finance/lead-sources")
async def finance_lead_sources(x_admin_password: Optional[str] = Header(None)):
    """The approved lead-source list (same as the Sales Quotation module) + Brand / general."""
    _admin_only(x_admin_password)
    from catalogue_data import LEAD_SOURCES
    return {"sources": list(LEAD_SOURCES) + ["Brand / general"]}


@router.get("/finance/payouts")
async def finance_payouts(month: Optional[str] = None, x_admin_password: Optional[str] = Header(None)):
    try:
        return await _finance_payouts(month, x_admin_password)
    except HTTPException:
        raise
    except Exception as exc:   # a 500 would reach the page as "Failed to fetch" (no CORS headers)
        raise HTTPException(status_code=500, detail=f"Could not load payouts: {exc}")


async def _finance_payouts(month: Optional[str], x_admin_password: Optional[str]):
    """Every payout line for a month (2026-12-05, per Shruti): partner costs on
    bookings (Partners & Expenses - month = bill date, else event date) and
    costs on + Other costs (salaries, rent... - month = the cost's month).
    Owner investment is money IN, so it is left out. ?month=YYYYMM (default:
    this month)."""
    _admin_only(x_admin_password)
    from datetime import datetime, timedelta, timezone
    ym = (month or datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y%m")).replace("-", "")[:6]
    if not re.fullmatch(r"20\d{2}(0[1-9]|1[0-2])", ym):
        raise HTTPException(status_code=400, detail="month must be YYYYMM")
    start = date(int(ym[:4]), int(ym[4:]), 1)
    end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    out = []
    ev = await database.fetch_all(
        """SELECT t.id, t.lead_id, t.person_name, t.role, t.assigned_to, t.amount, t.paid, t.paid_via,
                  t.bill_date, l.event_date, l.child_names, l.parent_name, l.status
           FROM event_team t JOIN leads l ON l.lead_id = t.lead_id
           WHERE COALESCE(t.amount, 0) <> 0 AND COALESCE(l.status, '') <> 'Cancelled'
             AND ((COALESCE(t.bill_date, l.event_date) >= :s AND COALESCE(t.bill_date, l.event_date) < :e)
                  -- 2026-12-07: still-unpaid payouts from earlier months carry into this month
                  OR (COALESCE(t.bill_date, l.event_date) < :s AND COALESCE(t.bill_date, l.event_date) >= :first
                      AND NOT t.paid AND COALESCE(t.paid_via, 'Pending') = 'Pending'))""",
        values={"s": start, "e": end, "first": date(int(START_YM[:4]), int(START_YM[4:]), 1)})
    for r in ev:
        pv = r["paid_via"] or ("Paid" if r["paid"] else "Pending")
        d0 = r["bill_date"] or r["event_date"]
        out.append({"source": "event", "id": r["id"], "person": (r["person_name"] or "").strip() or "(no name)",
                    "lead_id": r["lead_id"], "event": (r["child_names"] or r["parent_name"] or "").strip(),
                    "event_date": r["event_date"].isoformat() if r["event_date"] else None,
                    "date": (r["bill_date"] or r["event_date"]).isoformat() if (r["bill_date"] or r["event_date"]) else None,
                    "category": r["role"], "details": r["assigned_to"], "amount": float(r["amount"] or 0),
                    "paid_via": pv, "paid": pv != "Pending", "carried": bool(d0 and d0 < start)})
    oc = await database.fetch_all(
        """SELECT id, ym, spent_on, category, partner, COALESCE(reimbursed_to, partner) AS reimbursed_to, description, amount, paid,
                  COALESCE(paid_via, CASE WHEN paid THEN 'Paid' ELSE 'Pending' END) AS paid_via
           FROM finance_costs WHERE category NOT IN ('owner', 'income') AND (ym = :ym
                OR (ym < :ym AND ym >= :first AND COALESCE(paid_via, CASE WHEN paid THEN 'Paid' ELSE 'Pending' END) = 'Pending'))""",
        values={"ym": ym, "first": START_YM})
    for r in map(dict, oc):
        out.append({"source": "cost", "id": r["id"], "person": (r["partner"] or "").strip() or "(no partner)",
                    "lead_id": None, "event": None, "event_date": None,
                    "date": r["spent_on"].isoformat() if r.get("spent_on") else f"{r['ym'][:4]}-{r['ym'][4:]}-01",
                    "category": r["category"], "details": (r["description"] or "")
                    + (f" (reimbursed to {r['reimbursed_to']})" if r.get("reimbursed_to") and r["reimbursed_to"] != r.get("partner") else ""),
                    "amount": float(r["amount"] or 0),
                    "paid_via": r["paid_via"], "paid": r["paid_via"] != "Pending", "carried": r["ym"] < ym})
    return {"month": ym, "rows": out}


class EventPaidIn(BaseModel):
    paid_via: str
    by: Optional[str] = Field(None, max_length=80)


@router.post("/finance/payouts/event/{row_id}/paid")
async def set_event_payout_mode(row_id: int, body: EventPaidIn, x_admin_password: Optional[str] = Header(None)):
    """Payouts page (2026-12-06): change how one Partners & Expenses row was paid
    ('Pending' = unpaid). Same fields the booking's Partners & Expenses saves."""
    _admin_only(x_admin_password)
    from datetime import datetime
    if body.paid_via not in PAID_VIA:
        raise HTTPException(status_code=400, detail="Unknown payment mode.")
    paid = body.paid_via != "Pending"
    await database.execute(
        "UPDATE event_team SET paid_via = :v, paid = :p, "
        "paid_at = CASE WHEN :p THEN COALESCE(paid_at, :now) ELSE NULL END, updated_by = :by, updated_at = :now WHERE id = :id",
        {"v": body.paid_via, "p": paid, "now": datetime.utcnow(), "by": (body.by or "Finance page")[:80], "id": row_id})
    return {"ok": True}


class ReimbIn(BaseModel):
    reimbursed_to: Optional[str] = Field(None, max_length=200)


@router.post("/finance/costs/{cost_id}/reimbursed-to")
async def set_cost_reimbursed_to(cost_id: int, body: ReimbIn, x_admin_password: Optional[str] = Header(None)):
    """+ Other costs (2026-12-18): who the money actually went to. Blank = the partner."""
    _admin_only(x_admin_password)
    await database.execute("UPDATE finance_costs SET reimbursed_to = :r WHERE id = :id",
                           {"r": (body.reimbursed_to or "").strip() or None, "id": cost_id})
    return {"ok": True}


class PaidIn(BaseModel):
    paid_via: str


@router.post("/finance/costs/{cost_id}/paid")
async def set_cost_paid(cost_id: int, body: PaidIn, x_admin_password: Optional[str] = Header(None)):
    """Change how a cost was paid ('Pending' = unpaid)."""
    _admin_only(x_admin_password)
    if body.paid_via not in PAID_VIA:
        raise HTTPException(status_code=400, detail="Unknown payment mode.")
    await database.execute("UPDATE finance_costs SET paid_via = :v, paid = :p WHERE id = :id",
                           {"v": body.paid_via, "p": body.paid_via != "Pending", "id": cost_id})
    return {"ok": True}


class LeadSourceIn(BaseModel):
    lead_source: Optional[str] = Field(None, max_length=100)


@router.post("/finance/costs/{cost_id}/lead-source")
async def set_cost_lead_source(cost_id: int, body: LeadSourceIn, x_admin_password: Optional[str] = Header(None)):
    """Set / change the lead source of a marketing cost (2026-10-16). Empty = brand / general."""
    _admin_only(x_admin_password)
    await database.execute("UPDATE finance_costs SET lead_source = :s WHERE id = :id AND category = 'mkt'",
                           {"s": (body.lead_source or "").strip() or None, "id": cost_id})
    return {"ok": True}
