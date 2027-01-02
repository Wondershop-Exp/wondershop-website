"""
Day-before team confirmation email — 2026-11-29, per Shruti.

"send an email to sid, shruti & contact - 1 day before the party with ops
sheet as the attachment and in the email body - mention list of all members
who needs to be confirmed with ... the activity, volunteer name, their no.
and remarks if any. earlier we missed confirming with the photographer and
it got delayed, so we need to fix that".

Every day at PARTY_REMINDER_TIME (IST, default 10:00) each confirmed,
non-cancelled booking whose event is tomorrow gets one email to
PARTY_REMINDER_EMAILS with:
  - everyone on Partners & expenses (role, activity / details, name, phone
    from the partner list, notes) as a checklist to confirm with, and
  - ⚠ any service on the booking with nobody assigned yet (e.g. a
    photographer booked but no Photographer row) — the gap that got missed.
The Ops sheet goes as an HTML attachment (opens in any browser, printable).

  POST /api/admin/bookings/{lead_id}/team-reminder   send it now (button / test)
"""
import asyncio
import html
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Header, HTTPException

from config import settings
from database import database
from routers.admin import _require_admin

logger = logging.getLogger(__name__)
router = APIRouter()
IST = timezone(timedelta(hours=5, minutes=30))

DEFAULT_TO = "sharma.sidhant10@gmail.com, garg.shruti177@gmail.com"   # 2027-01-02, per Shruti: only Sid & Shruti
MITIKA = "mitikasangoi@gmail.com"
# Booked service → the Partners & expenses role(s) that cover it.
SERVICE_ROLES = [
    ("svc_host", "Host", {"host"}),
    ("svc_photo", "Photographer", {"photographer", "photography"}),
    ("svc_dj", "Music / DJ", {"music", "dj"}),
    ("svc_decor", "Decor", {"decor", "decorator"}),
    ("svc_cake", "Cake", {"cake"}),
    ("svc_activities", "Activities", {"activity", "volunteer", "lead volunteer"}),
    ("svc_pinata", "Piñata", {"pinata", "piñata", "decor"}),
]
NONE_VALUES = {"", "no selection", "none", "no"}


def _recipients() -> list:
    raw = DEFAULT_TO   # fixed list (2027-01-02) — the old PARTY_REMINDER_EMAILS setting had contact@ too
    return [x.strip() for x in raw.split(",") if x.strip()]


async def _phone_for(name: str) -> Optional[str]:
    try:
        v = await database.fetch_one(
            "SELECT primary_mobile, whatsapp_number FROM vendor_master WHERE LOWER(TRIM(name)) = LOWER(:n) "
            "OR LOWER(TRIM(primary_contact_name)) = LOWER(:n) ORDER BY is_active DESC LIMIT 1", values={"n": name.strip()})
    except Exception:
        return None
    return (v and (v["primary_mobile"] or v["whatsapp_number"])) or None


async def build_and_send(lead_id: int) -> dict:
    from routers.admin import get_booking_detail
    from routers.event_team import team_rows
    from routers.leads import _gmail_send
    from ops_sheet import ops_sheet
    pw = settings.ADMIN_PASSWORD
    d = await get_booking_detail(lead_id, pw)
    f = {x["field_key"]: x for s in d.get("sections") or [] for x in s.get("fields") or []}

    def val(k):
        x = f.get(k) or {}
        return "" if x.get("removed") else str(x.get("customer_choice") or "").strip()

    lead = dict(await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id}))
    team = await team_rows(lead_id)
    roles = {(r["category"] or "").strip().lower() for r in team}

    rows = []
    for r in team:
        nm = (r["partner"] or "").strip()
        if not nm:
            continue
        role_l = (r["category"] or "").strip().lower()
        rem = " · ".join(x for x in ((f.get(k) or {}).get("remarks") or "" for k, _l, need in SERVICE_ROLES if role_l in need) if x.strip())
        rows.append({"role": r["category"] or "—", "what": r["details"] or "", "name": nm,
                     "phone": await _phone_for(nm) or "", "notes": rem})
    gaps = []
    for key, label, need in SERVICE_ROLES:
        if key == "svc_activities":
            continue   # checked one by one below
        v = val(key)
        if v and v.lower() not in NONE_VALUES and not (roles & need):
            gaps.append(f"{label}: {v}")
    # every activity needs someone on it (2026-12-22, per Shruti — Pranvi's Mini Art Station was missed)
    import re as _re
    from ops_sheet import activity_coverage
    _acts = [_re.sub(r"\s+x\d+$", "", a.strip()) for a in _re.split(r",(?![^(]*\))", val("svc_activities")) if a.strip()]
    _acts += [t.get("name") for t in (d.get("to_be_confirmed") or []) if t.get("kind") == "custom" and str(t.get("status") or "") != "removed" and t.get("name")]
    for a, who in activity_coverage(_acts, team):
        if not who:
            gaps.append(f"Activity: {a} — nobody assigned")

    child = (str(lead.get("child_names") or "").split(",")[0] or "").strip()
    ed = lead["event_date"]
    when = ed.strftime("%a %d %b %Y") + (f", {lead['event_time']}" if lead.get("event_time") else "")
    venue = (lead.get("venue") or "").strip()
    title = f"Tomorrow: party #{lead_id}" + (f" — {child}'s birthday" if child else "") + f" ({ed.strftime('%d %b')})"

    e = lambda t: html.escape(str(t or ""))
    trs = "".join(
        f"<tr><td style='padding:6px 8px;border-top:1px solid #EEE'>☐</td>"
        f"<td style='padding:6px 8px;border-top:1px solid #EEE'><b>{e(x['role'])}</b></td>"
        f"<td style='padding:6px 8px;border-top:1px solid #EEE'>{e(x['what'])}</td>"
        f"<td style='padding:6px 8px;border-top:1px solid #EEE'>{e(x['name'])}</td>"
        f"<td style='padding:6px 8px;border-top:1px solid #EEE;white-space:nowrap'>"
        + (f"<a href='tel:{e(x['phone'])}'>{e(x['phone'])}</a>" if x["phone"] else "<span style='color:#B4232C'>no number</span>")
        + f"</td><td style='padding:6px 8px;border-top:1px solid #EEE;color:#6B6280'>{e(x['notes'])}</td></tr>" for x in rows)
    gap_html = ("<div style='background:#FDECEC;border-radius:10px;padding:10px 12px;margin:14px 0;color:#8A1C1C'>"
                "<b>⚠ Booked but nobody assigned yet — sort these today:</b><ul style='margin:6px 0 0'>"
                + "".join(f"<li>{e(g)}</li>" for g in gaps) + "</ul></div>") if gaps else ""
    # Strict packup (2026-12-05, per Shruti) — highlighted at the top.
    from routers.sales_leads import _fmt_time_12h as _t12
    pk = val("packup_time")
    strict = val("packup_strict").lower() in ("yes", "true", "1")
    strict_txt = (f"Strict packup: the venue must be cleared by {_t12(pk) or pk or 'the packup time (not set yet!)'} — tell the whole team.") if strict else ""
    strict_html = (f"<div style='background:#C53030;color:#fff;border-radius:10px;padding:10px 12px;margin:14px 0;font-weight:700'>⚠ {e(strict_txt)}</div>") if strict else ""
    entry = val("child_entry")   # birthday child entry (2027-01-01)
    entry_html = (f"<div style='background:#FFF7E6;border:1px solid #F6C667;border-radius:10px;padding:10px 12px;margin:14px 0'>"
                  f"<b>🎂 Birthday child entry</b> — confirm the song / music and who cues it:<div style='white-space:pre-wrap;margin-top:4px'>{e(entry)}</div></div>") if entry else ""
    notes = [x for x in (val("notes_special_instructions"), val("notes_changes_updates"), val("activities_notes")) if x]
    body_html = (
        "<div style='font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;color:#2D2140;font-size:14px;max-width:720px'>"
        f"<h2 style='margin:0 0 4px'>{e(title)}</h2>"
        f"<div style='color:#6B6280'>{e(when)}{(' · ' + e(venue)) if venue else ''} · {e(lead.get('parent_name'))} {e(lead.get('phone'))}</div>"
        + strict_html + gap_html + entry_html
        + "<p><b>Confirm with everyone below today</b> (time, venue, what they're bringing). Tick them off as you go.</p>"
        + ("<table style='border-collapse:collapse;width:100%;font-size:13.5px'><tr style='background:#F7F3FF;text-align:left'>"
           "<th style='padding:6px 8px'></th><th style='padding:6px 8px'>Role</th><th style='padding:6px 8px'>Activity / details</th>"
           "<th style='padding:6px 8px'>Name</th><th style='padding:6px 8px'>Phone</th><th style='padding:6px 8px'>Remarks</th></tr>" + trs + "</table>"
           if rows else "<p style='color:#B4232C'><b>No one is on Partners &amp; expenses for this party yet.</b></p>")
        + ("<h3 style='margin:18px 0 4px'>Notes on the booking</h3>" + "".join(f"<p style='margin:4px 0'>{e(n)}</p>" for n in notes) if notes else "")
        + "<p style='color:#6B6280;font-size:12.5px;margin-top:18px'>The full Ops sheet is attached (open it in a browser to print).</p></div>")
    text = (title + "\n" + when + (f" · {venue}" if venue else "") + "\n\n"
            + (f"⚠ {strict_txt}\n\n" if strict else "")
            + (f"🎂 Birthday child entry: {entry}\n\n" if entry else "")
            + ("⚠ Booked but nobody assigned:\n" + "\n".join("- " + g for g in gaps) + "\n\n" if gaps else "")
            + "Confirm with:\n" + "\n".join(f"- {x['role']}{(' (' + x['what'] + ')') if x['what'] else ''}: {x['name']} {x['phone']}{(' — ' + x['notes']) if x['notes'] else ''}" for x in rows)
            + ("\n\nNotes:\n" + "\n".join(notes) if notes else ""))
    sheet = await ops_sheet(lead_id, pw)
    pdf = ops_pdf(sheet.body.decode("utf-8") if isinstance(sheet.body, bytes) else str(sheet.body))
    att = [(f"Ops sheet #{lead_id}.pdf", pdf, "application", "pdf")] if pdf else \
          [(f"Ops sheet #{lead_id}.html", sheet.body, "text", "html")]
    sent = []
    to_list = _recipients()
    # Mitika only for parties she's on: sales lead, or on Partners & expenses (2027-01-02)
    if "mitika" in f"{lead.get('event_sales_lead') or ''}".lower() or any(
            "mitika" in (r.get("partner") or "").lower() for r in team):
        to_list.append(MITIKA)
    for to in to_list:
        await _gmail_send(to, f"✅ Confirm the team — {title}", text, body_html, att)
        sent.append(to)
    logger.info(f"Lead #{lead_id}: day-before team email sent to {sent} ({len(rows)} people, {len(gaps)} gaps)")
    return {"sent_to": sent, "people": len(rows), "unassigned": gaps}


def ops_pdf(page_html: str) -> Optional[bytes]:
    """The Ops sheet page as a PDF (2026-11-29, per Shruti — "it should be pdf
    of what I download from the bookings panel"). xhtml2pdf draws the same
    HTML; the core PDF fonts have no ₹ or emoji, so those are swapped for
    text. Returns None (caller attaches the HTML) if conversion fails."""
    import io
    import re as _re
    try:
        from xhtml2pdf import pisa
    except Exception:
        logger.warning("xhtml2pdf not installed — attaching the Ops sheet as HTML")
        return None
    h = page_html.replace("₹", "Rs. ").replace("☑", "[x]").replace("☐", "[ ]").replace("✓", "OK")
    h = _re.sub(r"<div class='bar'>.*?</div>", "", h, flags=_re.S)
    h = _re.sub(r"<t[dh] class='noprint[^']*'>.*?</t[dh]>", "", h, flags=_re.S)   # message buttons (2026-12-10)
    h = _re.sub(r"<script>.*?</script>", "", h, flags=_re.S)
    h = _re.sub("[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]", "", h)
    h = h.replace("</style>", "body{font-family:Helvetica;font-size:9.5pt;padding:0}.kvi span{padding-right:6px}"
                              "table{width:100%}td,th{vertical-align:top}</style>", 1)
    out = io.BytesIO()
    try:
        res = pisa.CreatePDF(h, dest=out, encoding="utf-8")
        if res.err:
            raise RuntimeError(f"{res.err} errors")
    except Exception:
        logger.exception("Ops sheet PDF conversion failed — attaching HTML")
        return None
    return out.getvalue()


@router.post("/admin/bookings/{lead_id}/team-reminder")
async def send_now(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _require_admin(x_admin_password)   # sales team too (2026-12-18, per Shruti)
    try:
        return await build_and_send(lead_id)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(f"Lead #{lead_id}: team reminder failed")
        raise HTTPException(status_code=500, detail=f"Couldn't send: {exc}")


async def run_for(day) -> list:
    rows = await database.fetch_all(
        "SELECT lead_id FROM leads WHERE is_booking = TRUE AND status <> 'Cancelled' AND event_date = :d ORDER BY lead_id",
        values={"d": day})
    done = []
    for r in rows:
        flag = f"team_reminder_{r['lead_id']}_{day.isoformat()}"
        if await database.fetch_one("SELECT key FROM app_flags WHERE key = :k", values={"k": flag}):
            continue
        await database.execute("INSERT INTO app_flags (key) VALUES (:k) ON CONFLICT DO NOTHING", values={"k": flag})
        try:
            await build_and_send(r["lead_id"])
            done.append(r["lead_id"])
        except Exception:
            logger.exception(f"Lead #{r['lead_id']}: day-before team email failed")
    return done


async def scheduler():
    """Background loop (main.py): once a day at PARTY_REMINDER_TIME IST, for tomorrow's parties."""
    while True:
        try:
            now = datetime.now(IST)
            hh, mm = (getattr(settings, "PARTY_REMINDER_TIME", "") or "10:00").split(":")
            if now >= now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0):
                await run_for((now + timedelta(days=1)).date())
        except Exception as exc:
            logger.warning(f"Day-before team email loop failed: {exc}")
        await asyncio.sleep(300)
