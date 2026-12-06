"""
Decor checks — 2026-12-05, per Shruti (after Netra's party: bunting missed,
balloons not extended in an L, broken HBD light).

1. Components check ("decor hygiene"): Claude looks at the decor picture we
   made (the design picture on the decor job card) and the decor on the quote
   (inclusions + add-ons), lists every element it expects — e.g. Happy
   Birthday light, black & white bunting, check foil balloons, L balloon
   panel, cake table, balloon bunches, welcome board on easel, "7" light —
   and flags any element that's not on the job card's components, or has
   nobody against "who gets it". Runs on the button, and every day for parties
   in the next 3 days; issues are emailed to Shruti and the booking's sales lead.

2. Photo match: the decorator's "Full decor" photo vs our design picture,
   side by side on decor-approvals.html, with Claude listing the differences
   (shape, missing elements, colours). Runs by itself when the decorator (or
   the team) uploads the full decor photo, and on the button; differences are
   emailed to Shruti.

3. decor-approvals.html: one phone-friendly list of upcoming / recent decor
   job cards with both checks, compare view and Approve / Ask re-take.

  POST /api/admin/decor-job/{lead_id}/check-components
  POST /api/admin/decor-job/{lead_id}/check-photo
  GET  /api/admin/decor-approvals
Columns on decor_job_cards: comp_check, comp_checked_at, photo_check,
photo_checked_at (migration 096). Needs ANTHROPIC_API_KEY on Railway.
"""
import asyncio
import base64
import hashlib
import html
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional, Tuple

import httpx
from fastapi import APIRouter, Header, HTTPException

from config import settings
from database import database
from routers.admin import _require_admin

logger = logging.getLogger(__name__)
router = APIRouter()
IST = timezone(timedelta(hours=5, minutes=30))
SITE = "https://www.wondershopexperiences.com"
OWNER_EMAIL = "contact@wondershopexperiences.com"
CHECK_TIME = "11:00"   # IST, daily components check for the next 3 days


def _admin(pw):
    if _require_admin(pw) != "admin":
        raise HTTPException(status_code=403, detail="Admins only.")


def _j(v, default):
    if v is None:
        return default
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return default


# ─── Claude ────────────────────────────────────────────────────────────────

def _shrink(data: bytes, mime: str) -> Tuple[bytes, str]:
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im.thumbnail((1400, 1400))
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="JPEG", quality=85)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        return data, mime


async def _image(url: str) -> Optional[Tuple[bytes, str]]:
    """Bytes of a decor picture: our own decor-job photos straight from the
    database, anything else over HTTPS (site images, decor refs)."""
    if not url:
        return None
    m = re.search(r"/api/decor-job/img/([A-Za-z0-9_-]{16,64})", url)
    if m:
        r = await database.fetch_one("SELECT image, image_type FROM decor_job_photos WHERE token = :t", values={"t": m.group(1)})
        if r and str(r["image_type"]).startswith("image/"):
            return _shrink(bytes(r["image"]), r["image_type"])
        return None
    if url.startswith("img/") or url.startswith("/"):
        url = SITE + "/" + url.lstrip("/")
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
            r = await c.get(url)
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
            return _shrink(r.content, r.headers["content-type"].split(";")[0])
    except Exception:
        logger.warning(f"Decor check: couldn't fetch {url[:120]}")
    return None


async def _claude(images: List[Tuple[bytes, str]], prompt: str, max_tokens: int = 1800) -> dict:
    if not settings.ANTHROPIC_API_KEY:
        raise RuntimeError("ANTHROPIC_API_KEY is not set on Railway, so the AI check can't run yet.")
    content: List[dict] = []
    for data, mime in images:
        content.append({"type": "image", "source": {"type": "base64", "media_type": mime,
                                                    "data": base64.b64encode(data).decode()}})
    content.append({"type": "text", "text": prompt})
    async with httpx.AsyncClient(timeout=120) as client:
        r = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": settings.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": settings.ANTHROPIC_MODEL, "max_tokens": max_tokens,
                  "messages": [{"role": "user", "content": content}]})
    if r.status_code != 200:
        raise RuntimeError(f"Claude API error {r.status_code}: {r.text[:300]}")
    out = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
    m = re.search(r"\{.*\}", out, re.S)
    if not m:
        raise RuntimeError("The AI check didn't return a result.")
    return json.loads(m.group(0))


# ─── card helpers ──────────────────────────────────────────────────────────

async def _card(lead_id: int) -> dict:
    from routers.decor_jobs import _card_by_lead
    card = await _card_by_lead(lead_id)
    if not card:
        raise HTTPException(status_code=404, detail="Make the decor job card first.")
    return card


def design_pictures(card: dict, photos: List[dict]) -> List[dict]:
    """Our decor picture(s) — what the decorator was sent, venue photos excluded."""
    from routers.decor_jobs import _img_url
    hidden = set((card["data"] or {}).get("hide_pics") or [])
    pics = [p for p in (card["auto"] or {}).get("pictures") or [] if p.get("url") not in hidden and p.get("kind") != "venue"]
    pics += [{"url": _img_url(p["token"]), "label": "Extra reference"} for p in photos if p["kind"] == "ref"]
    return pics


def done_photo(card: dict, photos: List[dict]) -> Optional[dict]:
    """The decorator's full-decor photo (first photo box), else any photo they sent."""
    from routers.decor_jobs import _img_url
    pick = ((card["data"] or {}).get("compare_pick") or "").strip()
    team = next((p for p in photos if p["kind"] == "cmp"), None)
    if pick == "team" and team:   # our own photo at the venue (2026-12-05)
        return {"url": _img_url(team["token"]), "slot": "team", "label": "Our photo at the venue",
                "uploaded_at": team.get("uploaded_at")}
    done = [p for p in photos if p["kind"] == "done" and str(p.get("image_type") or "").startswith("image/")]
    if not done:
        return None
    order = [b.get("slot") for b in (card["data"] or {}).get("photos") or []]
    full = next((p for p in done if p["slot"] == pick), None) or next((p for p in done if p["slot"] == "full-decor"), None) or \
        sorted(done, key=lambda p: order.index(p["slot"]) if p["slot"] in order else 99)[0]
    label = next((b.get("label") for b in (card["data"] or {}).get("photos") or [] if b.get("slot") == full["slot"]), "Decor photo")
    return {"url": _img_url(full["token"]), "slot": full["slot"], "label": label,
            "uploaded_at": full.get("uploaded_at")}


async def _photos(card_id: int) -> List[dict]:
    from routers.decor_jobs import _photos as p
    return await p(card_id)


# ─── 1. components check ──────────────────────────────────────────────────

COMP_PROMPT = """You check a kids' party decor plan for Wondershop Experiences before the party.

The image(s) above are OUR decor picture / mockup for this party{pic_note}.
The decor on the client's quote:
  Decor: {decor_name}
  Theme: {theme}
  Inclusions: {spec}
  Add-ons: {addons}
  Colours: {colours}
  Special requests: {custom}

The decorator's job card lists these components (item | qty/size | notes | who gets it):
{comps}

Task:
1. List every physical decor ELEMENT the client should see, from the picture and the quote — be specific,
   e.g. "Happy Birthday LED light", "Black & white bunting", "Black & white check foil balloons",
   "L-shaped balloon panel (extends along the side wall)", "Cake table", "Balloon bunches",
   "Welcome board on easel", "Number 7 LED light". Include shape/size words that matter (L shape, arch, height).
   Ignore people, the room, furniture that's clearly the venue's, and the cake itself.
2. For each element, find the job card component that covers it (same thing, even if worded differently).
   Mark "missing" if no component covers it, "no_owner" if covered but "who gets it" is empty,
   otherwise "ok".
3. Also flag components that are on the card but not in the picture or quote ("extra"), only if it looks like a mistake.

Reply with ONLY JSON:
{{"elements":[{{"name":"...","source":"picture|quote|both","status":"ok|missing|no_owner","component":"matching card item or null","note":"short, optional"}}],
  "extra":[{{"component":"...","note":"..."}}],
  "summary":"one short line for the ops team"}}"""


async def run_comp_check(lead_id: int) -> dict:
    card = await _card(lead_id)
    photos = await _photos(card["id"])
    a, d = card["auto"] or {}, card["data"] or {}
    pics = design_pictures(card, photos)
    imgs = [x for x in [await _image(p["url"]) for p in pics[:2]] if x]
    comps = [c for c in d.get("components") or [] if c.get("on")]
    comp_txt = "\n".join(f"- {c.get('label')} | {c.get('qty') or '-'} | {c.get('notes') or '-'} | {c.get('by') or '(nobody)'}"
                         for c in comps) or "(none)"
    extras = []
    if d.get("balloons"):
        extras.append(f"Balloons (decorator brings): {d['balloons']}")
    if d.get("age_item") and d["age_item"] != "Not needed":
        extras.append(f"Age {a.get('age') or ''} {d['age_item']} (decorator brings)")
    if (d.get("cake_table") or "No") != "No":
        extras.append(f"Cake table: {d['cake_table']} (decorator brings)")
    if d.get("ours"):
        extras.append("From Wondershop: " + ", ".join(d["ours"]))
    if extras:
        comp_txt += "\nAlso on the card (materials): " + "; ".join(extras)
    prompt = COMP_PROMPT.format(
        pic_note="" if imgs else " — NO PICTURE AVAILABLE, use the quote only",
        decor_name=a.get("decor_name") or a.get("package") or "-", theme=a.get("theme") or "-",
        spec=" · ".join(a.get("spec") or []) or "-", addons=", ".join(a.get("addons") or []) or "-",
        colours=d.get("colours") or "-", custom=d.get("custom_requests") or "-", comps=comp_txt)
    res = await _claude(imgs, prompt)
    els = [e for e in res.get("elements") or [] if isinstance(e, dict) and e.get("name")]
    issues = [e for e in els if e.get("status") in ("missing", "no_owner")]
    out = {"elements": els, "extra": [x for x in res.get("extra") or [] if isinstance(x, dict)],
           "summary": str(res.get("summary") or "")[:300], "issues": len(issues),
           "had_picture": bool(imgs), "pictures": [p["url"] for p in pics[:2]],
           "at": datetime.now(IST).strftime("%d %b, %I:%M %p")}
    await database.execute("UPDATE decor_job_cards SET comp_check = CAST(:c AS JSONB), comp_checked_at = NOW() WHERE id = :id",
                           values={"c": json.dumps(out), "id": card["id"]})
    return out


# ─── 2. photo match ───────────────────────────────────────────────────────

PHOTO_PROMPT = """Image 1 is OUR decor mockup / design picture for a kids' party (Wondershop Experiences).
Image 2 is the photo the decorator sent of the decor they actually set up at the venue.
{comps}
Compare them like a strict decor supervisor. Look for:
- shape and layout (e.g. balloons should extend in an L shape / arch / along a wall, panel width, height),
- missing elements (bunting, lights, foil balloons, cutouts, welcome board, cake table, easel, age number),
- colours and balloon density/fullness,
- anything broken, unlit, sagging or messy.
Venue, lighting and camera angle will differ — ignore those. Don't nitpick small balloon placement.
For each difference give "box": where to circle it ON IMAGE 2 (the decorator's photo), as fractions of the
image width/height from the top-left corner: [left, top, width, height], each 0 to 1. For something missing,
box the spot where it should have been. Use null only if it can't be placed.

Reply with ONLY JSON:
{{"match": 0-100 (how close the setup is to the mockup),
  "differences":[{{"what":"short, specific, e.g. 'Balloon garland stops at the backdrop — mockup extends it in an L along the right wall'","severity":"high|medium|low",
                  "box":[x, y, w, h]}}],
  "good":["things that match well, short"],
  "summary":"one line"}}"""


async def run_photo_check(lead_id: int) -> dict:
    card = await _card(lead_id)
    photos = await _photos(card["id"])
    pics = design_pictures(card, photos)
    real = done_photo(card, photos)
    if not pics:
        raise HTTPException(status_code=400, detail="No decor picture on the job card to compare with.")
    if not real:
        raise HTTPException(status_code=400, detail="The decorator hasn't sent a decor photo yet.")
    mock = await _image(pics[0]["url"])
    shot = await _image(real["url"])
    if not mock or not shot:
        raise HTTPException(status_code=400, detail="Couldn't open one of the pictures.")
    comps = [c.get("label") for c in (card["data"] or {}).get("components") or [] if c.get("on") and c.get("label")]
    res = await _claude([mock, shot], PHOTO_PROMPT.format(
        comps=("The job card lists these components: " + ", ".join(comps) + ".") if comps else ""), 1500)
    diffs = [x for x in res.get("differences") or [] if isinstance(x, dict) and x.get("what")]
    for x in diffs:   # circle on the photo (2026-12-05): keep a sane box or drop it
        b = x.get("box")
        try:
            b = [max(0.0, min(1.0, float(n))) for n in b][:4] if isinstance(b, list) and len(b) >= 4 else None
        except (TypeError, ValueError):
            b = None
        x["box"] = b if b and b[2] > 0.01 and b[3] > 0.01 else None
    try:
        match = max(0, min(100, int(res.get("match"))))
    except (TypeError, ValueError):
        match = None
    out = {"match": match, "differences": diffs, "good": [str(x)[:200] for x in res.get("good") or []][:8],
           "summary": str(res.get("summary") or "")[:300], "mock": pics[0]["url"], "photo": real["url"],
           "photo_label": real["label"], "high": sum(1 for x in diffs if x.get("severity") == "high"),
           "at": datetime.now(IST).strftime("%d %b, %I:%M %p")}
    await database.execute("UPDATE decor_job_cards SET photo_check = CAST(:c AS JSONB), photo_checked_at = NOW() WHERE id = :id",
                           values={"c": json.dumps(out), "id": card["id"]})
    return out


# ─── emails ───────────────────────────────────────────────────────────────

async def _sales_lead_email(lead_id: int) -> Optional[str]:
    r = await database.fetch_one("SELECT event_sales_lead FROM leads WHERE lead_id = :id", values={"id": lead_id})
    nm = ((r and r["event_sales_lead"]) or "").strip().lower()
    if not nm:
        return None
    from routers.slack_meetings import _team
    team = _team()
    return team.get(nm) or team.get(nm.split()[0]) if nm else None


async def _title(lead_id: int) -> str:
    r = await database.fetch_one("SELECT child_names, event_date FROM leads WHERE lead_id = :id", values={"id": lead_id})
    child = (str((r and r["child_names"]) or "").split(",")[0] or "").strip()
    ed = r and r["event_date"]
    return f"#{lead_id}" + (f" {child}" if child else "") + (f" ({ed.strftime('%a %d %b')})" if ed else "")


async def email_comp_issues(lead_id: int, res: dict) -> None:
    from routers.leads import _gmail_send
    bad = [e for e in res.get("elements") or [] if e.get("status") in ("missing", "no_owner")]
    if not bad:
        return
    to = [OWNER_EMAIL] + [x for x in [await _sales_lead_email(lead_id)] if x and x != OWNER_EMAIL]
    title = await _title(lead_id)
    e = html.escape
    link = f"{SITE}/decor-approvals.html#{lead_id}"
    rows = "".join(f"<li><b>{e(x['name'])}</b> — {'not on the decor job card' if x['status'] == 'missing' else 'nobody is getting it (who gets it is empty)'}"
                   f"{(' · ' + e(x.get('note') or '')) if x.get('note') else ''}</li>" for x in bad)
    body_html = (f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#2D2140'>"
                 f"<h3 style='margin:0 0 6px'>Decor check — {e(title)}</h3>"
                 f"<p>The AI compared the decor picture and the quote with the decorator's job card. Please check:</p><ul>{rows}</ul>"
                 f"<p>{e(res.get('summary') or '')}</p>"
                 f"<p><a href='{link}'>Open the decor check</a> · fix it on the booking's Decor job card.</p></div>")
    text = f"Decor check — {title}\n\n" + "\n".join(
        f"- {x['name']}: {'not on the job card' if x['status'] == 'missing' else 'nobody is getting it'}" for x in bad) + f"\n\n{link}"
    await _gmail_send(", ".join(to), f"⚠ Decor items to check — {title}", text, body_html)


async def email_photo_diff(lead_id: int, res: dict) -> None:
    from routers.leads import _gmail_send
    diffs = [x for x in res.get("differences") or [] if x.get("severity") in ("high", "medium")]
    if not diffs:
        return
    title = await _title(lead_id)
    e = html.escape
    link = f"{SITE}/decor-approvals.html#{lead_id}"
    body_html = (f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#2D2140'>"
                 f"<h3 style='margin:0 0 6px'>Decor photo vs mockup — {e(title)}"
                 f"{(' · ' + str(res['match']) + '% match') if res.get('match') is not None else ''}</h3><ul>"
                 + "".join(f"<li><b>{e(x.get('severity', '').upper())}</b> {e(x['what'])}</li>" for x in diffs)
                 + f"</ul><table><tr><td><img src='{e(res['mock'])}' width='260'><br>Our mockup</td>"
                 f"<td><img src='{e(res['photo'])}' width='260'><br>Decorator's photo</td></tr></table>"
                 f"<p><a href='{link}'>Compare &amp; approve</a> — ask the decorator to fix it while they're still there.</p></div>")
    text = f"Decor photo vs mockup — {title}\n\n" + "\n".join(f"- [{x.get('severity')}] {x['what']}" for x in diffs) + f"\n\n{link}"
    await _gmail_send(OWNER_EMAIL, f"⚠ Decor doesn't match the mockup — {title}", text, body_html)


async def photo_check_in_background(lead_id: int) -> None:
    """Called after a full-decor photo lands (decorator link or team upload)."""
    try:
        res = await run_photo_check(lead_id)
        await email_photo_diff(lead_id, res)
    except HTTPException:
        pass
    except Exception:
        logger.exception(f"Lead #{lead_id}: decor photo check failed")


def kick_photo_check(lead_id: int) -> None:
    if settings.ANTHROPIC_API_KEY:
        asyncio.create_task(photo_check_in_background(lead_id))


# ─── endpoints ────────────────────────────────────────────────────────────

@router.post("/admin/decor-job/{lead_id}/check-components")
async def check_components(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    try:
        return await run_comp_check(lead_id)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(f"Lead #{lead_id}: components check failed")
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/admin/decor-job/{lead_id}/check-photo")
async def check_photo(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    try:
        return await run_photo_check(lead_id)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(f"Lead #{lead_id}: photo check failed")
        raise HTTPException(status_code=500, detail=str(exc))


@router.get("/admin/decor-approvals")
async def approvals(days_back: int = 4, days_ahead: int = 7, x_admin_password: Optional[str] = Header(None)):
    """Decor job cards for parties from a few days ago to next week."""
    _admin(x_admin_password)
    from routers.decor_jobs import title_of, link_for, _to_ist_str
    today = datetime.now(IST).date()
    rows = await database.fetch_all(
        """SELECT c.*, l.event_date, l.child_names, l.status, l.event_sales_lead FROM decor_job_cards c
           JOIN leads l ON l.lead_id = c.lead_id
           WHERE l.is_booking = TRUE AND l.status <> 'Cancelled' AND l.event_date BETWEEN :a AND :b
           ORDER BY l.event_date, c.lead_id""",
        values={"a": today - timedelta(days=max(0, min(days_back, 30))), "b": today + timedelta(days=max(0, min(days_ahead, 30)))})
    out = []
    for r in rows:
        r = dict(r)
        card = {"id": r["id"], "auto": _j(r.get("auto"), {}), "data": _j(r.get("data"), {}), "token": r["token"]}
        photos = await _photos(r["id"])
        pics = design_pictures(card, photos)
        real = done_photo(card, photos)
        boxes = (card["data"] or {}).get("photos") or []
        done_slots = {p["slot"] for p in photos if p["kind"] == "done"}
        from routers.decor_jobs import _img_url
        out.append({
            "lead_id": r["lead_id"], "title": title_of(card["auto"], card["data"]),
            "event_date": r["event_date"].isoformat() if r.get("event_date") else None,
            "child": (str(r.get("child_names") or "").split(",")[0] or "").strip(),
            "decorator": r.get("decorator") or "", "sales_lead": r.get("event_sales_lead") or "",
            "link": link_for(r["token"]),
            "approved_at": _to_ist_str(r.get("approved_at")), "approved_by": r.get("approved_by"),
            "rating": r.get("rating"), "rating_comment": r.get("rating_comment") or "",
            "rated_by": r.get("rated_by"), "rated_at": _to_ist_str(r.get("rated_at")),
            "design": [p["url"] for p in pics[:3]], "photo": real,
            "photos": [{"slot": b.get("slot"), "label": b.get("label"),
                        "url": next((_img_url(p["token"]) for p in photos if p["kind"] == "done" and p["slot"] == b.get("slot")), None),
                        "type": next(("video" if str(p.get("image_type") or "").startswith("video/") else "photo"
                                      for p in photos if p["kind"] == "done" and p["slot"] == b.get("slot")), b.get("type") or "photo")}
                       for b in boxes],
            "n_done": len([b for b in boxes if b.get("slot") in done_slots]), "n_boxes": len(boxes),
            "comp_check": _j(r.get("comp_check"), None), "photo_check": _j(r.get("photo_check"), None),
            "photo_check_stale": bool(real and (_j(r.get("photo_check"), {}) or {}).get("photo") != real["url"]),
            "compare_pick": (card["data"] or {}).get("compare_pick") or "",
            "team_photo": next((_img_url(p["token"]) for p in photos if p["kind"] == "cmp"), None),
            "components": [{"label": c.get("label"), "by": c.get("by") or "", "qty": c.get("qty") or ""}
                           for c in (card["data"] or {}).get("components") or [] if c.get("on")],
        })
    return {"items": out, "today": today.isoformat(), "ai": bool(settings.ANTHROPIC_API_KEY)}


# ─── daily components check ───────────────────────────────────────────────

def _sig(card_row) -> str:
    """What the check depends on: the card data + the decor pictures."""
    a = _j(card_row["auto"], {})
    d = _j(card_row["data"], {})
    blob = json.dumps({"c": d.get("components"), "p": [p.get("url") for p in a.get("pictures") or []],
                       "h": d.get("hide_pics"), "s": a.get("spec"), "ad": a.get("addons")}, sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()[:16]


async def run_daily() -> list:
    today = datetime.now(IST).date()
    rows = await database.fetch_all(
        """SELECT c.lead_id, c.auto, c.data FROM decor_job_cards c JOIN leads l ON l.lead_id = c.lead_id
           WHERE l.is_booking = TRUE AND l.status <> 'Cancelled' AND l.event_date BETWEEN :a AND :b""",
        values={"a": today, "b": today + timedelta(days=3)})
    done = []
    for r in rows:
        flag = f"decor_comp_check_{r['lead_id']}_{_sig(r)}"
        if await database.fetch_one("SELECT key FROM app_flags WHERE key = :k", values={"k": flag}):
            continue
        await database.execute("INSERT INTO app_flags (key) VALUES (:k) ON CONFLICT DO NOTHING", values={"k": flag})
        try:
            res = await run_comp_check(r["lead_id"])
            await email_comp_issues(r["lead_id"], res)
            done.append(r["lead_id"])
        except Exception:
            logger.exception(f"Lead #{r['lead_id']}: daily decor components check failed")
    return done


async def scheduler():
    """Background loop (main.py): daily at CHECK_TIME IST, re-checks a card only when it changed."""
    while True:
        try:
            now = datetime.now(IST)
            hh, mm = CHECK_TIME.split(":")
            if settings.ANTHROPIC_API_KEY and now >= now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0):
                await run_daily()
        except Exception as exc:
            logger.warning(f"Decor check loop failed: {exc}")
        await asyncio.sleep(1800)
