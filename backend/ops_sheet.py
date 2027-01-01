"""
Ops sheet for a booking — 2026-11-13, per Shruti (booking #1267: a decor note
Sidhant typed in the sales panel showed on the sales quote but not on the
booking's print, so the ops manager would have missed it):

  "instead of print on the booking page, can we have an ops sheet option
  where we list all options with comments, remarks, requests, T&C entered
  by the user?"

One printable page with everything ops needs, pulled live every time:
  * the booking's details, services and add-ons — the current value, the
    partner doing it and the booking remarks for each;
  * (2026-11-20, per Shruti) the partners from Partners & Expenses — "mention
    the partner as well, partner is mentioned in partner expenses, who is
    doing what" — on each service row and in a "Team — who is doing what"
    list (job, details, phone; never amounts). Partners are admin only, so
    the sales login sees neither (as on the booking page);
  * (2026-11-20) the booking's packing list: name, how much is packed and
    its links. Laid out for printing on A4 ("print friendly").
  * the sales panel's notes for each service (requirements.*.customization),
    read straight from the sales sheet, so edits made there after the lead
    was converted still show;
  * activities notes, to-be-confirmed items, event schedule, return gifts and
    delivery, the venue form (answers + photo/video count), the customer's own
    remarks from the website, notes / special instructions, T&C agreed by
    sales, and the money summary.

GET /api/admin/bookings/{lead_id}/ops-sheet   -> HTML (X-Admin-Password; sales login allowed)
"""
import html
import re
import json
import logging
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Header
from fastapi.responses import HTMLResponse

from database import database

logger = logging.getLogger(__name__)
router = APIRouter()

IST = timedelta(hours=5, minutes=30)
try:
    _SELF_SRC = open(__file__, encoding="utf-8").read()
except Exception:
    _SELF_SRC = ""


def activity_coverage(names, team) -> list:
    """[(activity, [who…])] — who on Partners & Expenses covers each activity
    (2026-12-22, per Shruti — Pranvi's Mini Art Station had nobody and
    nothing flagged it). An activity is covered by a row whose category or
    details names it (or its main word, e.g. "tattoo"); a spy hunt by its
    "Station N" / spy volunteer rows."""
    import re as _re
    out = []
    for n in names:
        base = _re.sub(r"\s*\(.*$", "", str(n or "")).strip()
        if not base:
            continue
        b = base.lower()
        words = [w for w in _re.findall(r"[a-z]+", b) if len(w) >= 5 and w not in ("station", "activity", "activities", "show", "stall", "party")]
        who = []
        for r in team or []:
            blob = f"{r.get('category') or ''} {r.get('details') or ''}".lower()
            hit = b in blob or any(w in blob for w in words[:2])
            if not hit and "spy" in b:
                hit = bool(_re.search(r"\bstation\s*\d|\bspy\b", blob))
            if hit and (r.get("partner") or "").strip():
                who.append(r["partner"].strip())
        out.append((base, list(dict.fromkeys(who))))
    return out
SKIP_VALUES = {"", "no", "no selection", "none", "0", "—", "-", "not selected", "no packaging"}

# Sales-panel requirement keys -> label shown on the sheet.
REQ_LABELS = [
    ("decor", "Decor"), ("host", "Host"), ("music", "Music"), ("photographer", "Photographer"),
    ("einvite_type", "E-Invite"), ("save_the_date", "Save the Date"), ("pinata_type", "Piñata"),
    ("pinata_bags", "Piñata bags"), ("cake", "Cake"), ("activity_notes", "Activities"),
    ("return_gifts", "Return gifts"), ("packaging", "Gift packaging"), ("return_gift_tags", "Gift tags"),
    ("rentals", "Tables & chairs"), ("physical_invites", "Physical invites"),
    ("host_gifts", "Host gifts"), ("pinata_fillings", "Piñata fillings"),
]


def _e(v) -> str:
    return html.escape(str(v if v is not None else ""))


def _j(v):
    if v is None:
        return None
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return None


def _nl(v) -> str:
    return _e(v).replace("\n", "<br>")


SITE = "https://www.wondershopexperiences.com/"


async def _decor_photo(lead_id: int, decor_val, sales_decor) -> Optional[str]:
    """Decor photo for the sheet: the customer's uploaded reference picture
    first, then the booked decor's catalogue photo, then the sales panel's
    tier/theme photo. None when nothing fits; never raises."""
    try:
        from routers.decor_refs import current_for_lead
        ref = await current_for_lead(lead_id)
        if ref and ref.get("image_url"):
            return ref["image_url"]
    except Exception:
        logger.exception(f"Lead #{lead_id}: ops sheet couldn't read the decor reference")
    try:
        import catalogue_data as cat
        from urllib.parse import quote
        path = None
        if decor_val:
            from routers.admin import _resolve_decor_override
            o = _resolve_decor_override(decor_val) or {}
            r = cat.resolve_decor(o.get("id"), o.get("p")) if o.get("id") else None
            path = r and r.get("image_path")
        if not path and sales_decor:
            path = cat.resolve_decor_image_by_name((sales_decor.get("theme_name") or "").strip() or None, sales_decor.get("selected"))
        return (SITE + quote(path)) if path else None
    except Exception:
        logger.exception(f"Lead #{lead_id}: ops sheet couldn't resolve the decor photo")
        return None


def _has(v) -> bool:
    return str(v or "").strip().lower() not in SKIP_VALUES


@router.get("/admin/bookings/{lead_id}/ops-sheet", response_class=HTMLResponse)
async def ops_sheet(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    from routers.admin import _require_admin, get_booking_detail
    from routers.sales_leads import _fmt_time_12h
    role = _require_admin(x_admin_password)
    d = await get_booking_detail(lead_id, x_admin_password)
    is_admin = role == "admin"
    team, phones = [], {}
    if is_admin:
        try:
            from routers.event_team import team_rows
            team = [r for r in await team_rows(lead_id) if (r.get("partner") or "").strip()]
            names = list({r["partner"].strip().lower() for r in team})
            if names:
                for vr in await database.fetch_all(
                        "SELECT name, primary_contact_name, primary_mobile, alternate_mobile FROM vendor_master "
                        "WHERE LOWER(TRIM(name)) = ANY(:n) OR LOWER(TRIM(primary_contact_name)) = ANY(:n)", values={"n": names}):
                    ph = vr["primary_mobile"] or vr["alternate_mobile"]
                    if ph and ph != "1111111111":
                        for k in (vr["name"], vr["primary_contact_name"]):
                            if k:
                                phones.setdefault(k.strip().lower(), ph)
        except Exception:
            logger.exception(f"Lead #{lead_id}: ops sheet couldn't read Partners & Expenses")
    packing = None
    if is_admin:
        try:
            from routers.packaging import list_for_booking, _summary
            pl = await list_for_booking(lead_id)
            packing = await _summary(pl) if pl else None
        except Exception:
            logger.exception(f"Lead #{lead_id}: ops sheet couldn't read the packing list")
    lead = dict(await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id}))
    pb = None
    try:
        pb = await database.fetch_one("SELECT * FROM lead_sales_playbook WHERE lead_id = :id", values={"id": lead_id})
        pb = dict(pb) if pb else None
    except Exception:
        logger.exception(f"Lead #{lead_id}: ops sheet couldn't read the sales sheet")
    reqs = (_j(pb.get("requirements")) if pb else None) or {}

    secs = {s["section"]: s["fields"] for s in d.get("sections") or []}
    fields = {f["field_key"]: f for fl in secs.values() for f in fl}

    def val(k):
        f = fields.get(k) or {}
        if f.get("removed"):
            return None
        v = f.get("assigned_value") if f.get("is_direct_write") and f.get("assigned_value") else f.get("customer_choice")
        return (str(v).strip() or None) if v is not None else None

    def t12(k):
        v = val(k)
        return (_fmt_time_12h(v) or v) if v else None

    out = []
    # ── header ──
    child = val("child_names") or ""
    ages = val("child_ages") or ""
    try:
        from event_naming import event_name
        title = event_name(lead)
    except Exception:
        title = f"{child.split(',')[0].strip()}'s Birthday" if child else "Birthday party"
    now = (datetime.utcnow() + IST).strftime("%d %b %Y, %I:%M %p")
    out.append(f"<h1>{_e(title)} <span class='bk'>· Booking #{lead_id}</span></h1><div class='sub'>Ops sheet · {_e(d.get('status') or '')}"
               f" · printed {now} IST</div>")

    def kv_table(rows):
        rows = [(k, v) for k, v in rows if v not in (None, "")]
        if not rows:
            return ""
        return "<table class='kv'>" + "".join(f"<tr><th>{_e(k)}</th><td>{v}</td></tr>" for k, v in rows) + "</table>"

    def kv_grid(rows):
        """Two columns of label/value pairs (2026-11-13: saves space at the top)."""
        rows = [(k, v) for k, v in rows if v not in (None, "")]
        if not rows:
            return ""
        return "<div class='kv2'>" + "".join(f"<div class='kvi'><span>{_e(k)}</span><b>{v}</b></div>" for k, v in rows) + "</div>"

    maps = val("venue_maps_link")
    _ed = val("event_date")
    try:
        _ed = datetime.strptime(_ed[:10], "%Y-%m-%d").strftime("%a, %d %b %Y") if _ed else _ed
    except ValueError:
        pass
    out.append("<h2>Event &amp; customer</h2>" + kv_grid([
        ("Event date", _e(_ed)), ("Event time", _e(t12("event_time"))),
        ("Venue handover", _e(t12("venue_handover_time") or "To be confirmed")),
        ("Packup", (_e(t12("packup_time")) if t12("packup_time") else
                    ("<b style='color:#C53030'>⚠ Not given yet — get it from the venue</b>" if "restaurant" in (val("location_type") or "").lower() else "To be confirmed"))
                   + (" <span style='background:#C53030;color:#fff;border-radius:4px;padding:1px 6px;font-size:11px'>STRICT — venue must be cleared by then</span>"
                      if str(val("packup_strict")).strip().lower() in ("yes", "true", "1") else "")),
        ("Venue", _e(val("venue")) + (f" · <a href='{_e(maps)}'>Map</a>" if maps else "")),
        ("Venue type", _e(val("location_type"))), ("Pincode / city", _e(" · ".join(x for x in [val("pincode"), val("city")] if x))),
        ("Parent", _e(val("parent_name"))), ("Phone", _e(val("phone"))), ("Email", _e(val("email"))),
        ("On-site contact", _e(" · ".join(x for x in [val("venue_contact_name"), val("venue_contact_phone")] if x))),
        ("Birthday child", _e(child + (f" (turning {ages})" if ages else ""))), ("Kids", _e(val("kids_count"))),
        ("Theme", _e(val("theme"))), ("Sales lead", _e(lead.get("event_sales_lead"))),
        ("Lead source", _e(lead.get("lead_source"))),
    ]))

    if is_admin:
        if packing:
            pr = packing["progress"]
            state = (f"✅ Packed by {_e(packing['submitted_by'])} ({_e(packing['submitted_at'])})" if packing.get("submitted_at")
                     else f"{pr['checked']} of {pr['total']} items packed")
            staff = SITE + packing["share_url"].lstrip("/")
            edit = f"{SITE}packaging.html?lead_id={lead_id}"
            out.append("<h2>Packing list</h2><div class='pack'>"
                       f"<b>📦 {_e(packing['title'])}</b> · {state}"
                       f"<div class='lnk'>Staff link (for packing): <a href='{_e(staff)}'>{_e(staff)}</a></div>"
                       f"<div class='lnk noprint'>Edit the list: <a href='{_e(edit)}'>{_e(edit)}</a></div></div>")
        else:
            out.append("<h2>Packing list</h2><p class='muted'>No packing list yet — make one from the booking page "
                       "(📦 Make packing list) or in Slack #packing.</p>")

    # ── services & add-ons: value | partner | booking remarks | sales notes ──
    req_note = {}
    for k, lbl in REQ_LABELS:
        c = (reqs.get(k) or {}).get("customization") if isinstance(reqs.get(k), dict) else None
        if c and str(c).strip():
            req_note[k] = str(c).strip()
    decor_img = await _decor_photo(lead_id, val("svc_decor"), reqs.get("decor") if isinstance(reqs.get("decor"), dict) else None)
    # Every service / add-on is listed, selected or not (2026-11-13, per
    # Shruti: "so that our team knows that they have not selected").
    F = {f["field_key"]: f for sec in ("Services", "Add-ons") for f in (secs.get(sec) or [])}

    # Which Partners & Expenses categories belong to which service row.
    SVC_CATS = {"svc_decor": ("decor",), "svc_host": ("host",), "svc_activities": ("activit", "volunteer", "lead volunteer"),
                "svc_dj": ("music", "dj"), "svc_photo": ("photo",), "svc_gifts": ("return gift",), "svc_cake": ("cake",),
                "svc_pinata": ("pinata", "piñata"), "svc_einvite": ("e-invite", "einvite", "invite")}
    used_team = set()

    def team_for(k):
        cats = SVC_CATS.get(k)
        if not cats or not team:
            return None
        hits = [r for r in team if (r.get("category") or "").strip().lower().startswith(cats)]
        if not hits:
            return None
        used_team.update(id(r) for r in hits)
        seen, out_ = set(), []
        for r in hits:
            line = _e(r["partner"].strip()) + (f" <span class='hint'>· {_e(r['details'])}</span>" if (r.get("details") or "").strip() else "")
            if line not in seen:
                seen.add(line); out_.append(line)
        return "<br>".join(out_)

    def part(k, sub=None):
        """(selection, partner, remark) for one booking field, or None when empty."""
        f = F.get(k)
        if not f or f.get("removed"):
            return None
        v, partner, rm = f.get("customer_choice"), f.get("assigned_value"), f.get("remarks")
        if not is_admin:
            partner = None          # partners are not shown to the sales team
        elif team_for(k):
            partner = None          # filled from Partners & Expenses below
        if k in ("addon_custom", "addon_decor_custom"):   # JSON [{"name","price"}]
            items = _j(v) or []
            v = ", ".join(f"{x.get('name')} (₹{x.get('price')})" for x in items if isinstance(x, dict) and x.get("name")) or None
        if not (_has(v) or _has(partner) or _has(rm) or f.get("sales_remarks")):
            return None
        sel = (f"{_e(sub)}: " if sub else "") + (_nl(v) if _has(v) else "—")
        tp = team_for(k) if is_admin and not sub else None
        return sel, (tp or (_e(partner) if _has(partner) else "")), (_nl(rm) if _has(rm) else ""), (f.get("sales_remarks") or "")

    def sreq(k):
        r = reqs.get(k)
        x = (r.get("selected") if isinstance(r, dict) else None)
        return str(x).strip() if _has(x) else None

    NS = "<span class='ns'>Not selected</span>"
    rows = []

    def notes_for(*keys):
        return [req_note[k] for k in keys if k in req_note]

    def row(label, parts, always=True, extra=None, pic="", notes=()):
        parts = [x for x in parts if x]
        # the booking's Sales remarks (conversion note + live sales note) when
        # it has them, else the sales panel's note for this section
        srm = [x[3] for x in parts if x[3]]
        notes = srm or [n for n in notes if n]
        parts = [x for x in parts if not (x[0].endswith("—") and not x[1] and not x[2])] if srm else parts
        if not parts and not notes and not always:
            return
        if parts:
            sel = "<br>".join(x[0] for x in parts)
            partner = "<br>".join(x[1] for x in parts if x[1])
            rm = "<br>".join(x[2] for x in parts if x[2])
        else:
            sel, partner, rm = NS, "", ""
        if extra:
            sel += "".join(f"<div class='xsub'>{x}</div>" for x in extra)
        # sales panel notes for this section, read live (2026-11-13)
        sel += "".join(f"<div class='note'>📝 <b>Sales:</b> {_nl(n)}</div>" for n in notes)
        rows.append(f"<tr{'' if parts else ' class=nsr'}><td class='lbl'>{_e(label)}</td><td>{sel}{pic if parts else ''}</td>"
                    f"<td>{partner}</td><td>{rm}</td></tr>")

    def sales_part(k, sub=None):
        x = sreq(k)
        return ((f"{_e(sub)}: " if sub else "") + _e(x) + " <span class='hint'>(sales panel)</span>", "", "", "") if x else None

    pic = f"<div><img class='dimg' src='{_e(decor_img)}' alt='Decor'></div>" if decor_img else ""
    row("Decor", [part("svc_decor")] + [part(k, l) for k, l in (
        ("addon_decor_cake_table", "Cake table"), ("addon_decor_age_light", "Age light"), ("addon_decor_cutouts", "Cutouts"),
        ("addon_decor_welcome", "Welcome arch + board"), ("addon_decor_welcome_board", "Welcome board"),
        ("addon_decor_welcome_arch", "Welcome arch"), ("addon_decor_custom", "Custom items"))], pic=pic, notes=notes_for("decor"))
    row("Host", [part("svc_host")], notes=notes_for("host"))
    sugg = [str(x.get("text")).strip() for x in (_j((pb or {}).get("new_activity_suggestions")) or [])
            if isinstance(x, dict) and str(x.get("text") or "").strip()]
    # Custom activities added on the booking / sales quote (2026-12-07, per
    # Shruti — #… go carting + balloon shoot were missing from the ops sheet).
    _cust = [t for t in (d.get("to_be_confirmed") or []) if t.get("kind") == "custom"
             and str(t.get("status") or "").lower() != "removed"]
    _cust_part = (("Custom: " + ", ".join(_e(t.get("name") or t.get("label")) + ("" if str(t.get("status") or "").lower() == "confirmed"
                                                                                  else " <span class='hint'>(to be confirmed)</span>")
                                          for t in _cust)), "", "", "") if _cust else None
    # Who covers each activity — anything with nobody is flagged in red (2026-12-22)
    _acts = [a.strip() for a in __import__("re").split(r",(?![^(]*\))", val("svc_activities") or "") if a.strip()] \
        + [t.get("name") for t in _cust if t.get("name")]
    _cov = activity_coverage([__import__("re").sub(r"\s+x\d+$", "", a) for a in _acts], team) if is_admin else []
    _cov_html = ["<b>" + _e(a) + "</b> — " + (_e(", ".join(w)) if w else "<span style='color:#C53030;font-weight:700'>⚠ NOBODY ASSIGNED</span>")
                 for a, w in _cov]
    row("Activities", [part("svc_activities"), _cust_part], extra=_cov_html, notes=notes_for("activity_notes")
        + (["Not in our list yet (to evaluate): " + ", ".join(sugg)] if sugg else []))
    row("Music", [part("svc_dj"), part("addon_dj_lights", "Lights"), part("addon_dj_smoke", "Smoke machine")], notes=notes_for("music"))
    row("Piñata", [part("svc_pinata")], notes=notes_for("pinata_type"))
    row("Photographer", [part("svc_photo")], notes=notes_for("photographer"))
    pk, nt, own = part("addon_gift_packaging"), part("addon_gift_note"), part("addon_gift_pack_qty", "Customer's own gifts to pack")
    row("Return gifts", [part("svc_gifts"), own], extra=[
        "Packaging: " + (pk[0] if pk else "No packaging"),
        "Personalised thank-you notes: " + (nt[0] if nt else "No"),
    ] + [x for x in ((pk[2] if pk else ""), (nt[2] if nt else "")) if x],
        notes=notes_for("return_gifts", "packaging", "return_gift_tags"))
    row("E-Invite", [part("svc_einvite")], notes=notes_for("einvite_type", "save_the_date"))
    row("Cake", [part("svc_cake"), part("svc_cake_price", "Price")], notes=notes_for("cake"))
    rows.append("<tr class='grp'><td colspan='4'>Add-ons</td></tr>")
    row("Tables", [part("addon_rent_tables"), part("addon_rent_table_cover", "Table cover")], notes=notes_for("rentals"))
    row("Chairs", [part("addon_rent_chairs", "Chiavari chairs"), part("addon_rent_kids_chairs", "Kids' crossback chairs")])
    row("Tables & chairs setup notes", [part("addon_rent_notes")], always=False)
    row("Host gifts", [sales_part("host_gifts")], notes=notes_for("host_gifts"))
    row("Piñata bags", [part("addon_pinata_bags") or sales_part("pinata_bags")], notes=notes_for("pinata_bags"))
    row("Piñata fillings", [part("addon_pinata_fillings") or sales_part("pinata_fillings")], notes=notes_for("pinata_fillings"))
    row("Physical invites", [part("addon_phys_inv_qty", "Quantity"), part("addon_phys_inv_notes", "Notes")],
        notes=notes_for("physical_invites"))
    row("Custom add-ons", [part("addon_custom")])
    # Finalized decor design (2026-12-22): "id|name" → the name
    _dz = (val("addon_decor_design") or "").strip()
    if _dz:
        rows.append(f"<tr><td class='lbl'>Decor design</td><td colspan='3'>{_e(_dz.partition('|')[2] or _dz)}</td></tr>")
    # Safety net (2026-12-22, per Shruti — "make sure every single thing in the
    # booking is present in the ops sheet"): any Services / Add-ons field with a
    # value that this sheet doesn't show by name (custom fields added on the
    # booking, new add-ons) is listed here, so nothing is ever left out.
    _shown = set(re.findall(r"[\"']([a-z][a-z0-9_]+)[\"']", _SELF_SRC))
    _extra = []
    for _k, _f in F.items():
        if _k in _shown or _f.get("removed"):
            continue
        _v = str(_f.get("customer_choice") or _f.get("assigned_value") or "").strip()
        if not _v or _v.lower() in SKIP_VALUES:
            continue
        _extra.append((_f.get("label") or _k, _v, _f.get("remarks") or ""))
    if _extra:
        rows.append("<tr class='grp'><td colspan='4'>Other items on the booking</td></tr>")
        for _l, _v, _rm in _extra:
            rows.append(f"<tr><td class='lbl'>{_e(_l)}</td><td>{_nl(_v)}</td><td></td><td>{_nl(_rm) if _rm else ''}</td></tr>")
    rows.append("<tr class='grp'><td colspan='4'>Requests</td></tr>")
    for k, lbl in (("notes_special_instructions", "Special requests"), ("notes_changes_updates", "Last-minute changes")):
        x = val(k)
        sx = str((pb or {}).get(k) or "").strip()
        sales = (f"<div class='note'>📝 <b>Sales sheet:</b> {_nl(sx)}</div>" if sx and sx != (x or "").strip() else "")
        rows.append(f"<tr{'' if (x or sales) else ' class=nsr'}><td class='lbl'>{lbl}</td><td colspan='3'>"
                    f"{_nl(x) if x else '<span class=ns>None</span>'}{sales}</td></tr>")
    # ⚠ Not assigned (2026-12-22, per Shruti): every service / activity on the
    # booking with nobody on Partners & Expenses, at the top of the services.
    if is_admin:
        _gaps = [f"Activity: {a}" for a, w in _cov if not w]
        for _k, _lbl in (("svc_decor", "Decor"), ("svc_host", "Host"), ("svc_dj", "Music / DJ"), ("svc_photo", "Photographer"),
                         ("svc_cake", "Cake"), ("svc_pinata", "Piñata")):
            _v = (val(_k) or "").strip()
            if _v and _v.lower() not in SKIP_VALUES and not team_for(_k) and not ((F.get(_k) or {}).get("assigned_value") or "").strip():
                if not (_k == "svc_host" and "included" in _v.lower() and any("station" in (r.get("details") or "").lower() for r in team)):
                    _gaps.append(f"{_lbl}: {_v}")
        if _gaps:
            out.append("<div style='border:2px solid #C53030;background:#FFF6F6;border-radius:10px;padding:10px 14px;margin:12px 0'>"
                       "<b style='color:#C53030'>⚠ Nobody assigned yet — add them in Partners &amp; Expenses:</b><ul style='margin:6px 0 0'>"
                       + "".join(f"<li>{_e(g)}</li>" for g in _gaps) + "</ul></div>")
    # Birthday child entry (2027-01-01, per Shruti) — songs, dance, parents' plans
    if (val("child_entry") or "").strip():
        out.append("<div style='border:2px solid #F6C667;background:#FFF7E6;border-radius:10px;padding:10px 14px;margin:12px 0'>"
                   f"<b>🎂 Birthday child entry</b><div style='white-space:pre-wrap;margin-top:4px'>{_nl(val('child_entry'))}</div></div>")
    # Host app content + host brief for this party (2027-01-01, per Shruti)
    if is_admin:
        try:
            from routers.theme_content import match_theme, party_content
            _th = await match_theme(lead_id)
            _pc = (await party_content(lead_id))["content"]
        except Exception:
            _th, _pc = None, {}
        try:
            from routers.theme_content import theme_full as _tfull
            _tc = await _tfull(_th)
        except Exception:
            _tc = (_th or {}).get("content") or {}
        _bits = [f"{len(_tc.get('quiz') or []) + len(_pc.get('quiz') or [])} quiz questions",
                 f"{len(_tc.get('games') or []) + len(_pc.get('games') or [])} games",
                 "storyline" if (_tc.get("storyline") or _pc.get("storyline")) else "no storyline",
                 "script" if (_tc.get("script") or _pc.get("script")) else "no script"]
        out.append("<div class='noprint' style='border:1px solid #E3DCEE;border-radius:10px;padding:10px 14px;margin:12px 0'>"
                   f"<b>📚 Party kit</b> — {_e((_th or {}).get('title') or 'no theme matched')}: {_e(', '.join(_bits))} · "
                   f"<a href='{SITE}theme-content.html?lead={lead_id}' target='_blank'>add questions / games / team brief</a>"
                   + (f"<div style='margin-top:6px;white-space:pre-wrap'><b>📌 Team brief:</b> {_nl(_pc.get('brief'))}</div>" if _pc.get("brief") else "")
                   + "</div>")
    # Host checklist link (2026-12-24, per Shruti — its own page of checkboxes, linked here)
    if is_admin:
        try:
            _hc = await database.fetch_one("SELECT token, stations, ticks, opened_at FROM host_checklists WHERE lead_id = :id", values={"id": lead_id})
        except Exception:
            _hc = None
        _ed = f"{SITE}host-checklists.html?lead={lead_id}"
        if _hc:
            try:
                from routers.host_checklists import live as _hc_live, _progress as _hc_prog
                _hc_flags = _hc_prog(await _hc_live(lead_id, _j(_hc["stations"]) or []), _j(_hc["ticks"]) or {})["flags"]
            except Exception:
                _hc_flags = []
            _hl = f"{SITE}host-checklist.html?t={_hc['token']}"
            out.append(f"<div class='noprint' style='border:1px solid #E3DCEE;border-radius:10px;padding:10px 14px;margin:12px 0'>"
                       f"<b>🧑‍🏫 Host checklist</b> — <a href='{_e(_hl)}' target='_blank'>open the host's checklist</a> · "
                       f"<a href='{_e(_ed)}' target='_blank'>edit</a>{'' if _hc['opened_at'] else ' · host hasn’t opened it yet'}"
                       + "".join(f"<div style='color:#C53030;font-weight:700;margin-top:4px'>⚑ {_e(fl)}</div>" for fl in _hc_flags)
                       + f"<div style='font-size:12px;word-break:break-all;color:#6C4AB6;margin-top:4px'>{_e(_hl)}</div></div>")
        else:
            out.append(f"<div class='noprint' style='border:1px dashed #C53030;border-radius:10px;padding:10px 14px;margin:12px 0'>"
                       f"<b>🧑‍🏫 Host checklist</b> — not made yet · <a href='{_e(_ed)}' target='_blank'>make it &amp; get the host's link</a></div>")
    out.append("<h2>Services &amp; add-ons</h2><table class='grid svc'><thead><tr><th>Item</th><th>Selection</th>"
               f"<th>{'Partner' if is_admin else ''}</th><th>Booking remarks</th></tr></thead><tbody>"
               + "".join(rows) + "</tbody></table>")

    # Who is doing what (Partners & Expenses, admin only — no amounts).
    if is_admin and team:
        # WhatsApp message per partner with their own ready time (2026-12-10, per
        # Shruti): default 30 min before the party; date, day, time, venue, venue
        # type and Maps — no kids count. Copy button; hidden when printed.
        from routers.event_team import _hm
        _ev = _hm(val("event_time"))
        def _t12(h, m):
            return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"
        ready_default = ""
        if _ev:
            _mins = _ev[0] * 60 + _ev[1] - 30
            ready_default = _t12((_mins // 60) % 24, _mins % 60)
        try:
            _area = __import__("event_naming").area_of(val("venue"), val("city"))
        except Exception:
            _area = ""
        _d = val("event_date")
        try:
            _dd = datetime.strptime(_d[:10], "%Y-%m-%d")
            _n = _dd.day
            _day = _dd.strftime("%a") + f", {_n}{'th' if 11 <= _n % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(_n % 10, 'th')} " + _dd.strftime("%b")
        except (TypeError, ValueError):
            _day = _d or ""
        msg_info = {"day": _day, "time": t12("event_time") or "", "venue": val("venue") or "", "maps": val("venue_maps_link") or "",
                    "vtype": val("location_type") or "", "area": _area,
                    "child": ((val("child_names") or "").split(",")[0].strip().split(" ")[0].title()),
                    "age": (val("child_ages") or "").split(",")[0].strip()}
        from routers.event_team import minutes_before as _mb
        _spy = "spy" in (val("svc_activities") or "").lower()
        def _ready_for(r):
            """Reach time per role (2027-01-01): host 1 h, volunteers 1.5 h, decorator 3 h (not before handover), others 30 min."""
            if not _ev:
                return ""
            _m = _ev[0] * 60 + _ev[1] - _mb(r.get("category") or "", r.get("details") or "", _spy)
            if re.search(r"bubble", f"{r.get('category') or ''} {r.get('details') or ''}", re.I):   # 30 min before the show
                from routers.event_team import show_time_from_schedule as _sts
                _sh = _sts(val("event_schedule_text"))
                if _sh:
                    _m = _sh[0] * 60 + _sh[1] - 30
            if (r.get("category") or "").lower().startswith("decor"):   # not before the venue lets us in
                _ho = _hm(val("venue_handover_time"))
                if _ho:
                    _m = max(_m, _ho[0] * 60 + _ho[1])
            return _t12((_m // 60) % 24, _m % 60)
        trs = []
        for i, r in enumerate(team):
            ph = phones.get(r["partner"].strip().lower())
            trs.append(f"<tr><td class='lbl'>{_e(r.get('category') or '—')}</td><td>{_e(r['partner'])}</td>"
                       f"<td>{_e(r.get('details') or '')}</td><td class='ph'>{_e(ph or '')}</td>"
                       f"<td class='noprint msgc'><input class='rt' id='rt{i}' value='{_e(_ready_for(r))}' placeholder='Ready by' aria-label='Ready by'>"
                       f"<button type='button' onclick='copyMsg({i})'>📋 Copy message</button></td></tr>")
        team_js = [{"job": r.get("category") or "", "name": r["partner"], "details": r.get("details") or ""} for r in team]
        out.append("<h2>Team — who is doing what</h2><table class='grid'><thead><tr><th>Job</th><th>Partner</th>"
                   "<th>Details</th><th>Phone</th><th class='noprint msgc'>Ready by · message</th></tr></thead><tbody>" + "".join(trs) + "</tbody></table>"
                   + "<script>var WS_MSG=" + json.dumps(msg_info).replace("</", "<\\/") + ",WS_TEAM=" + json.dumps(team_js).replace("</", "<\\/") + ";"
                   + r"""
function ordAge(a){var n=parseInt(a,10);if(!n)return a;var s=(n%100>=11&&n%100<=13)?'th':({1:'st',2:'nd',3:'rd'}[n%10]||'th');return n+s;}
function copyMsg(i){
  var m=WS_MSG,t=WS_TEAM[i],ready=(document.getElementById('rt'+i).value||'').trim();
  var first=(t.name||'').trim().split(/\s+/)[0];
  // 2027-01-01, per Shruti: no party start time; volunteers "reach by", others "be ready by"
  var vol=/volunteer/i.test(t.job||'');
  var head='*Event confirmed: '+m.day+(ready?' | '+ready.replace(/\s+/g,''):'')+'*';
  var L=[head,'','Hi '+first+'! 👋',''];
  L.push('📅 '+m.day);
  if(ready) L.push('⏰ Please '+(vol?'reach':'be ready')+' by *'+ready+'*');
  L.push('🎯 Your job: '+(t.job||'')+(t.details?' – '+t.details:''));
  if(m.venue) L.push('📍 '+m.venue);
  if(m.vtype) L.push('🏠 Venue type: '+m.vtype);
  if(m.maps) L.push('','*Maps Link*: '+m.maps);
  L.push('','Please reply 👍 to confirm.');
  var txt=L.join('\n');
  function done(){var b=document.querySelectorAll('.msgc button')[i];if(b){var o=b.textContent;b.textContent='✓ Copied';setTimeout(function(){b.textContent=o;},1500);}}
  if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(txt).then(done,function(){fb(txt);done();});}else{fb(txt);done();}
}
function fb(txt){var a=document.createElement('textarea');a.value=txt;document.body.appendChild(a);a.select();try{document.execCommand('copy');}catch(e){}a.remove();}
</script>""")
    elif is_admin:
        out.append("<h2>Team — who is doing what</h2><p class='muted'>No partners added yet — add them in "
                   "Partners &amp; Expenses on the booking page.</p>")

    if val("activities_notes"):
        out.append("<h2>Activity notes</h2><div class='box'>" + _nl(val("activities_notes")) + "</div>")
    # Only items still open (2026-11-13, booking #1267: confirmed ones were
    # listed here too, which read as if they still needed confirming).
    def _inr(v):
        try:
            return f"₹{float(v):,.0f}"
        except (TypeError, ValueError):
            return _e(v)
    tbc = [t for t in (d.get("to_be_confirmed") or []) if str(t.get("status") or "pending").strip().lower() != "confirmed"]
    if tbc:
        out.append("<h2>To be confirmed</h2><ul>" + "".join(
            f"<li>{_e(t.get('label') or t.get('name'))} — {_e(t.get('status') or 'pending')}"
            f"{(' · ' + _inr(t.get('price'))) if t.get('price') not in (None, '') else ''}</li>" for t in tbc) + "</ul>")

    # Live T-shirt printing reminder + checklist (2026-11-19, per Shruti).
    _ts = " ".join(x or "" for x in (val("svc_activities"), val("svc_gifts"))).lower()
    if "t-shirt printing" in _ts or "tshirt printing" in _ts:
        try:
            _ck = json.loads(val("ops_tshirt_checklist") or "{}") or {}
        except (TypeError, ValueError):
            _ck = {}
        _bx = lambda k: "☑" if _ck.get(k) else "☐"
        out.append("<h2>Live T-shirt printing — get from the client (WhatsApp)</h2><ul style='list-style:none;padding-left:4px'>"
                   f"<li>{_bx('card')} Design card shared with the client</li>"
                   f"<li>{_bx('designs')} Designs received from the client"
                   f"{(' — ' + _e(str(_ck.get('count'))) + ' design(s)') if _ck.get('count') else ' (count to be confirmed by the party planner)'}</li>"
                   f"<li>{_bx('names')} List of kids' names received</li></ul>")

    sched = val("event_schedule_text")
    if sched:
        rows = []
        for line in sched.splitlines():
            if not line.strip():
                continue
            tm, _, item = line.partition("\t")
            tm, item = (tm.strip(), item.strip()) if item else ("", tm.strip())
            rows.append(f"<tr><td class='lbl'>{_e(_fmt_time_12h(tm) or tm)}</td><td>{_e(item)}</td></tr>")
        out.append("<h2>Event schedule</h2><table class='grid'>" + "".join(rows) + "</table>")

    # ── return gifts ──
    go = d.get("gift_order") or {}
    gd = kv_table([
        ("Gift order", _e(go.get("status_label")) + (f" · ₹{go.get('total'):,.0f}" if isinstance(go.get("total"), (int, float)) else "")),
        ("Delivery address", _e(lead.get("gift_delivery_address"))),
        ("Address type", _e(lead.get("gift_delivery_address_type"))),
        ("Maps link", (f"<a href='{_e(lead.get('gift_delivery_maps_link'))}'>Map</a>" if lead.get("gift_delivery_maps_link") else "")),
        ("Contact", _e(" · ".join(x for x in [lead.get("gift_delivery_contact"), lead.get("gift_delivery_contact_phone")] if x))),
        ("Required by", _e(lead.get("gift_required_by_date"))),
    ])
    if gd:
        out.append("<h2>Return gifts</h2>" + gd)

    # ── venue form ──
    try:
        from routers.venue_info import admin_get as _ven
        v = await _ven(lead_id, x_admin_password)
        answered = [r for r in v["rows"] if r.get("answer")]
        if not (v.get("updated_at") or v.get("media")):
            out.append("<h2>Venue details (customer form)</h2><p class='muted'>The customer hasn't filled the venue form yet"
                       " — share it from the booking page (Venue Details).</p>")
        elif answered or v.get("media"):
            out.append("<h2>Venue details (customer form)</h2><table class='kv'>" + "".join(
                f"<tr><th>{_e(r['label'])}</th><td>{_e(r['answer'])}</td></tr>" for r in answered) + "</table>"
                + (f"<p class='muted'>{len(v['media'])} venue photo(s)/video(s) on the booking page"
                   f"{' · tags: ' + _e(', '.join(sorted({t for m in v['media'] for t in m['tags']}))) if any(m['tags'] for m in v['media']) else ''}.</p>"
                   if v.get("media") else "")
                + (f"<p class='muted'>Still unanswered: {_e(', '.join(v['missing']))}</p>" if v.get("missing") else ""))
    except Exception:
        logger.exception(f"Lead #{lead_id}: ops sheet couldn't read the venue form")

    # ── customer requests, notes, T&C ──
    notes = [("Customer's remarks (website)", lead.get("remarks"))]   # special requests / changes are in the table above
    notes = [(k, x) for k, x in notes if x and str(x).strip()]
    if notes:
        out.append("<h2>Requests &amp; notes</h2>" + "".join(f"<h3>{_e(k)}</h3><div class='box'>{_nl(x)}</div>" for k, x in notes))
    tnc = val("terms_conditions") or (pb or {}).get("terms_conditions")
    out.append("<h2>Terms &amp; conditions</h2>"
               + (f"<h3>Agreed with the client (sales)</h3><div class='box'>{_nl(tnc)}</div>" if tnc else "")
               + "<p class='muted'>Standard T&amp;C: wondershopexperiences.com/terms.html</p>")

    # ── money ──
    bill = kv_table([
        ("Grand total", _e(val("bill_grand_total"))), ("Advance", _e(val("bill_advance"))),
        ("Balance due", _e(val("bill_balance"))), ("Payment status", _e(val("bill_payment_status"))),
    ])
    if bill:
        out.append("<h2>Billing</h2>" + bill)
    pe = [(k, val(k)) for k in ("post_event_missing_items", "post_event_client_feedback", "post_event_internal_notes")]
    if any(x for _k, x in pe):
        out.append("<h2>Post-event notes</h2>" + kv_table([(fields[k]["label"] if k in fields else k, _nl(x)) for k, x in pe]))

    css = """
body{font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#2D2140;margin:0;padding:24px;font-size:13px}
.bar{position:sticky;top:0;background:#fff;padding:8px 0 12px;text-align:right}
.bar button{background:#E65A96;color:#fff;border:none;border-radius:8px;padding:9px 16px;font-weight:700;cursor:pointer}
h1{font-size:22px;margin:0}.sub{color:#6B6280;margin:2px 0 14px}
h2{font-size:15px;color:#6C4AB6;border-bottom:2px solid #EDE6FA;padding-bottom:4px;margin:20px 0 8px;break-after:avoid}
h3{font-size:12.5px;margin:10px 0 4px;color:#2D2140}
table{border-collapse:collapse;width:100%}
.kv th{text-align:left;width:190px;color:#6B6280;font-weight:600;padding:4px 8px;vertical-align:top}
.kv td{padding:4px 8px;vertical-align:top}
.grid th{background:#F7F3FF;text-align:left;padding:6px 8px;font-size:12px}
.grid td{border-top:1px solid #F0E9FA;padding:6px 8px;vertical-align:top}
.grid td.lbl{font-weight:700;white-space:nowrap}
.kv2{display:grid;grid-template-columns:1fr 1fr;gap:2px 22px}
.kvi{display:flex;gap:8px;padding:3px 0;border-bottom:1px dashed #F0E9FA;break-inside:avoid}
.kvi span{color:#6B6280;font-weight:600;min-width:110px;flex:none}.kvi b{font-weight:500}
.dimg{max-width:240px;max-height:170px;border-radius:8px;margin-top:6px;border:1px solid #EDE6FA;display:block}
.sn td{background:#FFFBF0}
.ns{color:#B0A6C2;font-style:italic}.nsr td.lbl{color:#9A90AD}
.grp td{background:#F7F3FF;font-weight:700;color:#6C4AB6;font-size:12px;padding:5px 8px}
.xsub{font-size:12px;color:#5B4F70;margin-top:3px}
.note{background:#FFF6E3;border-radius:6px;padding:4px 7px;margin-top:4px;color:#5B4B2A}
.hint{font-weight:400;color:#8B7FA0}
.box{background:#FBF9FF;border:1px solid #EDE6FA;border-radius:8px;padding:8px 10px;white-space:normal}
.muted{color:#8B7FA0}
a{color:#6C4AB6}
tr{break-inside:avoid}
.bk{font-weight:500;color:#6B6280;font-size:16px}
.pack{background:#FBF9FF;border:1px solid #EDE6FA;border-radius:8px;padding:8px 10px}
.lnk{font-size:11.5px;color:#5B4F70;margin-top:3px;word-break:break-all}
.ph{white-space:nowrap}
.msgc{white-space:nowrap}.msgc .rt{width:84px;padding:4px 6px;border:1px solid #D8CFEA;border-radius:6px;font:inherit;font-size:12px;margin-right:4px}
.msgc button{padding:4px 8px;border:1px solid #D8CFEA;border-radius:6px;background:#fff;font:inherit;font-size:12px;cursor:pointer}
.svc td:nth-child(1){width:15%}.svc td:nth-child(3){width:20%}.svc td:nth-child(4){width:24%}
thead{display:table-header-group}
/* Print (2026-11-20, per Shruti — "the ops sheet should be print friendly"):
   A4, black on white, compact; table headers repeat on every page, rows and
   headings don't split; links print as plain text; buttons hidden. */
@page{size:A4;margin:11mm 10mm}
@media print{
  .bar,.noprint{display:none!important}
  body{padding:0;font-size:10.5pt;color:#000;-webkit-print-color-adjust:exact;print-color-adjust:exact}
  h1{font-size:16pt}.bk{font-size:12pt;color:#333}.sub{color:#333;margin-bottom:8px}
  h2{font-size:11.5pt;color:#000;border-bottom:1.5px solid #000;margin:12px 0 5px;break-after:avoid;page-break-after:avoid}
  h3{color:#000}
  .grid th{background:#eee!important;color:#000;border:1px solid #999;font-size:9.5pt;padding:3px 5px}
  .grid td{border:1px solid #bbb;padding:3px 5px}
  .kv th,.kv td{padding:2px 5px;border-bottom:1px solid #ddd}
  .kvi{border-bottom:1px solid #ddd;padding:1px 0}.kvi span{color:#333}
  .grp td{background:#f2f2f2!important;color:#000;border:1px solid #999}
  .nsr td{padding-top:1px;padding-bottom:1px;font-size:9pt}.ns,.nsr td.lbl{color:#777}
  .note{background:#f7f7f7!important;border:1px solid #ddd;color:#000}
  .box,.pack{background:#fff!important;border:1px solid #999}
  .hint,.muted,.xsub,.lnk{color:#333}
  a{color:#000;text-decoration:none}
  .dimg{max-width:150px;max-height:105px}
  table,tr,td,.kvi,.box,.pack{break-inside:avoid;page-break-inside:avoid}
}
"""
    page = (f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>Ops sheet #{lead_id}</title>"
            f"<style>{css}</style></head><body><div class='bar'><button onclick='window.print()'>🖨 Print</button></div>"
            + "".join(out) + "</body></html>")
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})
