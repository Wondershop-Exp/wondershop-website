"""
Host folder docs — 2027-01-01, per Shruti: "in the packing list, add host
folder — things the host will be given to conduct the event: the script,
quiz, Guess in 10 (I'll upload a doc/pdf or paste), team scoring sheet
(standard). Not all events have all docs — I'll select from a standard repo.
Docs need to be digitized and editable, and may change per event." Plus:
"team will need to give a print to the host — a link to view the doc and
print it, in the packing list. Same for the welcome poster."

  kit_docs             the standard library (title, kind, theme, text)
  packaging_host_docs  one packing list's copies — edited per event; a
                       file (welcome poster, a PDF) can be attached instead.

Admin
  GET    /api/admin/kit-docs                       library
  POST   /api/admin/kit-docs                       add  {title, kind, theme_key, body}
  POST   /api/admin/kit-docs/{id}                  save
  DELETE /api/admin/kit-docs/{id}
  POST   /api/admin/kit-docs/extract               upload .docx / .pdf / .txt -> its text
  GET    /api/admin/packaging/lists/{id}/host-docs
  POST   /api/admin/packaging/lists/{id}/host-docs          add {doc_id} (copies it in)
  POST   /api/admin/packaging/lists/{id}/host-docs/file     add a file (form: file, title)
  POST   /api/admin/packaging/host-docs/{hid}               save {title, body}
  DELETE /api/admin/packaging/host-docs/{hid}
Packing team (list token)
  GET    /api/pack/{token}/host-docs/{hid}         print page (or the file)
Migration 106.
"""
import html
import io
import json
import re
import zipfile
from datetime import timedelta, timezone
from typing import Optional

from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel

from database import database
from routers.admin import _require_admin, _to_ist_str

router = APIRouter()
API_BASE = "https://wondershop-website-production.up.railway.app"
KINDS = {"script": "Script", "quiz": "Quiz", "guess": "Guess in 10", "score": "Team score sheet",
         "hunt": "Scavenger / Horcrux hunt", "poster": "Welcome poster", "other": "Other"}


def _admin(pw):
    if _require_admin(pw) != "admin":
        raise HTTPException(status_code=403, detail="Admins only.")


def _s(v, n) -> str:
    return str(v or "").strip()[:n]


class DocIn(BaseModel):
    title: str
    kind: str = "other"
    theme_key: Optional[str] = None
    body: str = ""
    changed_by: Optional[str] = None


class AddIn(BaseModel):
    doc_id: int
    changed_by: Optional[str] = None


class EditIn(BaseModel):
    title: str
    body: str = ""
    changed_by: Optional[str] = None


def _doc(r) -> dict:
    r = dict(r)
    return {"id": r["id"], "title": r["title"], "kind": r["kind"], "kind_label": KINDS.get(r["kind"], r["kind"]),
            "theme_key": r["theme_key"], "body": r["body"] or "", "updated_at": _to_ist_str(r["updated_at"]),
            "updated_by": r["updated_by"], "file_name": r.get("file_name"),
            "has_file": bool(r.get("file_mime"))}


# ─── library ──────────────────────────────────────────────────────────────

@router.post("/admin/kit-docs/{doc_id}/file")
async def doc_file(doc_id: int, file: UploadFile = File(...), x_admin_password: Optional[str] = Header(None)):
    """Attach a file (PDF / picture) to a library doc — printed as it is."""
    _admin(x_admin_password)
    mime = (file.content_type or "").lower()
    if mime not in ("application/pdf", "image/jpeg", "image/png", "image/webp"):
        raise HTTPException(400, "Attach a PDF or a picture (JPG / PNG).")
    data = await file.read()
    if not data or len(data) > 30 * 1024 * 1024:
        raise HTTPException(400, "The file must be under 30 MB.")
    await database.execute("UPDATE kit_docs SET file_data = :d, file_mime = :m, file_name = :n, updated_at = NOW() WHERE id = :id",
                           values={"d": data, "m": mime, "n": _s(file.filename, 200), "id": doc_id})
    r = await database.fetch_one("SELECT id, title, kind, theme_key, body, updated_at, updated_by, file_name, file_mime FROM kit_docs WHERE id = :id", values={"id": doc_id})
    if not r:
        raise HTTPException(404, "Document not found.")
    return _doc(r)


@router.get("/pack/{token}/kit-file/{doc_id}")
async def kit_file(token: str, doc_id: int):
    if not await database.fetch_one("SELECT 1 FROM packaging_lists WHERE share_token = :t", values={"t": token}):
        raise HTTPException(404, "This packing list link isn't valid.")
    r = await database.fetch_one("SELECT file_data, file_mime, file_name FROM kit_docs WHERE id = :id", values={"id": doc_id})
    if not r or r["file_data"] is None:
        raise HTTPException(404, "No file.")
    return Response(content=bytes(r["file_data"]), media_type=r["file_mime"],
                    headers={"Content-Disposition": f'inline; filename="{(r["file_name"] or "file").replace(chr(34), "")}"'})


@router.get("/admin/kit-docs")
async def docs(x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    rows = await database.fetch_all("SELECT id, title, kind, theme_key, body, updated_at, updated_by, file_name, file_mime FROM kit_docs ORDER BY kind, title")
    return {"docs": [_doc(r) for r in rows], "kinds": KINDS}


@router.post("/admin/kit-docs")
async def add_doc(body: DocIn, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    if not body.title.strip():
        raise HTTPException(400, "Give the document a name.")
    i = await database.execute(
        "INSERT INTO kit_docs (title, kind, theme_key, body, updated_by) VALUES (:t, :k, :th, :b, :by) RETURNING id",
        values={"t": _s(body.title, 120), "k": body.kind if body.kind in KINDS else "other", "th": _s(body.theme_key, 40) or None,
                "b": _s(body.body, 100000), "by": _s(body.changed_by, 80) or None})
    return _doc(await database.fetch_one("SELECT * FROM kit_docs WHERE id = :id", values={"id": i}))


FORMATS = {
    "quiz": "a quiz: one question per line, then ' | ' and the answer, e.g. \"What is Harry's owl called? | Hedwig\". No numbering.",
    "guess": "a Guess in 10 game: one word / answer per line (put its clues after ' | ' if the document has clues). No numbering.",
    "hunt": "a scavenger / Horcrux hunt: one item, clue or riddle per line (a riddle's answer / hiding place after ' | '). No numbering.",
    "script": "a host script: short lines, one cue per line, keep section headings on their own line.",
    "score": "a team score sheet: 'Teams:' then one team per line as 'TEAM NAME | house | members', a blank line, 'Categories:' then one scoring category per line.",
}


async def _ai_format(text: str, kind: str, images=None) -> Optional[str]:
    """Claude reads the upload (text, or a photo / scan) and rewrites it in our
    one-per-line format (2027-01-01, per Shruti — "read it and make it into
    your own format; sometimes it can be an image")."""
    from config import settings
    if not settings.ANTHROPIC_API_KEY:
        return None
    from routers.decor_checks import _claude
    want = FORMATS.get(kind, "plain text, one point per line.")
    prompt = ("You are digitizing a Wondershop kids' party document. " + ("Read the attached image(s). " if images else "")
              + f"Rewrite its content as {want} Keep every item; fix obvious typos; drop page numbers, headers and footers. "
              + 'Reply with JSON only: {"text": "..."}' + ("" if images else "\n\nDOCUMENT:\n" + text[:60000]))
    try:
        out = await _claude(images or [], prompt, max_tokens=8000)
        return str(out.get("text") or "").strip() or None
    except Exception:
        return None


@router.post("/admin/kit-docs/extract")
async def extract(file: UploadFile = File(...), kind: str = Form("other"), x_admin_password: Optional[str] = Header(None)):
    """Digitize an uploaded doc (.docx / .pdf / .txt / a photo): its text in our
    format, to check and edit before saving."""
    _admin(x_admin_password)
    data = await file.read()
    name = (file.filename or "").lower()
    mime = (file.content_type or "").lower()
    text = ""
    if mime.startswith("image/") or name.endswith((".jpg", ".jpeg", ".png", ".webp", ".heic")):
        if mime not in ("image/jpeg", "image/png", "image/webp"):
            raise HTTPException(400, "Send the photo as JPG or PNG.")
        t = await _ai_format("", kind, images=[(data, mime)])
        if not t:
            raise HTTPException(400, "Couldn't read that picture (the AI reader needs the Anthropic key on Railway) — please type or paste the text.")
        return {"text": t[:100000], "title": re.sub(r"\.[a-z]+$", "", file.filename or "")[:120], "ai": True}
    try:
        if name.endswith(".docx"):
            x = zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml").decode("utf-8", "ignore")
            lines = []
            for p in re.findall(r"<w:p[ >].*?</w:p>", x, re.S):
                if "<w:tc>" in p:
                    pass
                t = "".join(re.findall(r"<w:t[^>]*>([^<]*)", p))
                lines.append(html.unescape(t))
            text = "\n".join(lines)
        elif name.endswith(".pdf"):
            import pypdfium2 as pdfium
            pdf = pdfium.PdfDocument(data)
            text = "\n\n".join(pdf[i].get_textpage().get_text_range() for i in range(len(pdf)))
        elif name.endswith((".txt", ".md")):
            text = data.decode("utf-8", "ignore")
        else:
            raise HTTPException(400, "Upload a .docx, .pdf or .txt file (or paste the text).")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "Couldn't read that file — please paste the text instead.")
    text = re.sub(r"\n{3,}", "\n\n", text.replace("\r", "")).strip()
    if not text and name.endswith(".pdf"):   # a scanned PDF: read its pages as pictures
        try:
            import pypdfium2 as pdfium
            pdf = pdfium.PdfDocument(data)
            imgs = []
            for i in range(min(len(pdf), 6)):
                b = io.BytesIO(); pdf[i].render(scale=1.6).to_pil().convert("RGB").save(b, "JPEG", quality=80); imgs.append((b.getvalue(), "image/jpeg"))
            text = await _ai_format("", kind, images=imgs) or ""
        except Exception:
            text = ""
    if not text:
        raise HTTPException(400, "No text found in that file — please paste the text instead.")
    ai = await _ai_format(text, kind) if kind in FORMATS else None
    return {"text": (ai or text)[:100000], "title": re.sub(r"\.[a-z]+$", "", file.filename or "")[:120], "ai": bool(ai)}


@router.post("/admin/kit-docs/{doc_id}")
async def save_doc(doc_id: int, body: DocIn, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    await database.execute(
        "UPDATE kit_docs SET title = :t, kind = :k, theme_key = :th, body = :b, updated_by = :by, updated_at = NOW() WHERE id = :id",
        values={"id": doc_id, "t": _s(body.title, 120) or "Untitled", "k": body.kind if body.kind in KINDS else "other",
                "th": _s(body.theme_key, 40) or None, "b": _s(body.body, 100000), "by": _s(body.changed_by, 80) or None})
    r = await database.fetch_one("SELECT * FROM kit_docs WHERE id = :id", values={"id": doc_id})
    if not r:
        raise HTTPException(404, "Document not found.")
    return _doc(r)


@router.delete("/admin/kit-docs/{doc_id}")
async def delete_doc(doc_id: int, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    await database.execute("DELETE FROM kit_docs WHERE id = :id", values={"id": doc_id})
    return {"ok": True}


# ─── one packing list's host folder ───────────────────────────────────────

async def host_docs_for(list_id: int, token: str) -> list:
    try:
        rows = await database.fetch_all(
            "SELECT id, title, kind, (file_data IS NOT NULL) AS is_file, file_name, updated_at FROM packaging_host_docs "
            "WHERE list_id = :l ORDER BY sort_order, id", values={"l": list_id})
    except Exception:
        return []
    return [{"id": r["id"], "title": r["title"], "kind": r["kind"], "kind_label": KINDS.get(r["kind"], r["kind"]),
             "is_file": bool(r["is_file"]), "file_name": r["file_name"], "updated_at": _to_ist_str(r["updated_at"]),
             "url": f"{API_BASE}/api/pack/{token}/host-docs/{r['id']}"} for r in rows]


async def _list(list_id: int):
    r = await database.fetch_one("SELECT id, share_token FROM packaging_lists WHERE id = :id", values={"id": list_id})
    if not r:
        raise HTTPException(404, "Packaging list not found.")
    return r


@router.get("/admin/packaging/lists/{list_id}/host-docs")
async def get_host_docs(list_id: int, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    lst = await _list(list_id)
    rows = await database.fetch_all("SELECT id, body FROM packaging_host_docs WHERE list_id = :l", values={"l": list_id})
    bodies = {r["id"]: r["body"] or "" for r in rows}
    out = await host_docs_for(list_id, lst["share_token"])
    for d in out:
        d["body"] = bodies.get(d["id"], "")
    return {"docs": out}


async def _score_default(list_id: int, body: str) -> str:
    """Team score sheet: the booking's teams (Harry Potter houses / sorting
    hat) filled in when we know them."""
    lead = await database.fetch_one(
        "SELECT l.lead_id, l.theme FROM packaging_lists p JOIN leads l ON l.lead_id = p.lead_id WHERE p.id = :id", values={"id": list_id})
    if not lead:
        return body
    hp = bool(re.search(r"harry|potter|hogwarts", (lead["theme"] or "").lower()))
    if hp:
        body = body.replace("TEAM RED | ", "TEAM RED | Gryffindor").replace("TEAM YELLOW | ", "TEAM YELLOW | Hufflepuff") \
                   .replace("TEAM BLUE | ", "TEAM BLUE | Ravenclaw").replace("TEAM GREEN | ", "TEAM GREEN | Slytherin")
    return body


@router.post("/admin/packaging/lists/{list_id}/host-docs")
async def add_host_doc(list_id: int, body: AddIn, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    await _list(list_id)
    d = await database.fetch_one("SELECT * FROM kit_docs WHERE id = :id", values={"id": body.doc_id})
    if not d:
        raise HTTPException(404, "Document not found in the library.")
    text = d["body"] or ""
    if d["kind"] == "score":
        text = await _score_default(list_id, text)
    n = await database.fetch_val("SELECT COUNT(*) FROM packaging_host_docs WHERE list_id = :l", values={"l": list_id})
    await database.execute(
        "INSERT INTO packaging_host_docs (list_id, doc_id, title, kind, body, sort_order, updated_by) VALUES (:l, :d, :t, :k, :b, :o, :by)",
        values={"l": list_id, "d": d["id"], "t": d["title"], "k": d["kind"], "b": text, "o": n or 0, "by": _s(body.changed_by, 80) or None})
    return await get_host_docs(list_id, x_admin_password)


@router.post("/admin/packaging/lists/{list_id}/host-docs/file")
async def add_host_file(list_id: int, file: UploadFile = File(...), title: str = Form(""), kind: str = Form("poster"),
                        uploaded_by: Optional[str] = Form(None), x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    await _list(list_id)
    mime = (file.content_type or "").lower()
    if mime not in ("application/pdf", "image/jpeg", "image/png", "image/webp"):
        raise HTTPException(400, "Upload a PDF or a picture (JPG / PNG).")
    data = await file.read()
    if not data or len(data) > 30 * 1024 * 1024:
        raise HTTPException(400, "The file must be under 30 MB.")
    n = await database.fetch_val("SELECT COUNT(*) FROM packaging_host_docs WHERE list_id = :l", values={"l": list_id})
    await database.execute(
        """INSERT INTO packaging_host_docs (list_id, title, kind, body, sort_order, file_data, file_mime, file_name, updated_by)
           VALUES (:l, :t, :k, '', :o, :d, :m, :n, :by)""",
        values={"l": list_id, "t": _s(title, 120) or KINDS.get(kind, "File"), "k": kind if kind in KINDS else "other",
                "o": n or 0, "d": data, "m": mime, "n": _s(file.filename, 200), "by": _s(uploaded_by, 80) or None})
    return await get_host_docs(list_id, x_admin_password)


@router.post("/admin/packaging/host-docs/{hid}")
async def save_host_doc(hid: int, body: EditIn, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    r = await database.fetch_one("SELECT list_id FROM packaging_host_docs WHERE id = :id", values={"id": hid})
    if not r:
        raise HTTPException(404, "Document not found.")
    await database.execute("UPDATE packaging_host_docs SET title = :t, body = :b, updated_by = :by, updated_at = NOW() WHERE id = :id",
                           values={"id": hid, "t": _s(body.title, 120) or "Untitled", "b": _s(body.body, 100000), "by": _s(body.changed_by, 80) or None})
    return await get_host_docs(r["list_id"], x_admin_password)


@router.delete("/admin/packaging/host-docs/{hid}")
async def delete_host_doc(hid: int, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    r = await database.fetch_one("SELECT list_id FROM packaging_host_docs WHERE id = :id", values={"id": hid})
    await database.execute("DELETE FROM packaging_host_docs WHERE id = :id", values={"id": hid})
    return await get_host_docs(r["list_id"], x_admin_password) if r else {"docs": []}


# ─── print page for the packing team ──────────────────────────────────────

def script_html(text: str) -> str:
    """Host script for print: title block, section headings, notes, read-aloud
    blocks, cues, numbered rules (2027-01-01, per Shruti)."""
    e = html.escape
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    out, title, top = [], [], True
    bold = lambda x: re.sub(r"^([^:]{2,40}:)", r"<b>\1</b>", e(x))
    for l in lines:
        sec = re.match(r"^(\d+)\.\s+([A-Z0-9 ’'&:–\-,!?]+)$", l)
        if top and not sec and not re.match(r"^HOST", l, re.I) and len(title) < 4:
            title.append(l); continue
        if top:
            top = False
            if title:
                out.append("<div style='text-align:center;margin-bottom:12px'>" + "".join(
                    f"<div style='font-weight:800;font-size:{20 if i == 0 else 16}px'>{e(x)}</div>" for i, x in enumerate(title)) + "</div>")
        m = None
        if sec:
            out.append(f"<h2 style='font-size:16px;color:#6C4AB6;border-bottom:2px solid #EEE8FA;margin:16px 0 6px;padding-bottom:3px'>{sec.group(1)}. {e(sec.group(2))}</h2>")
        elif (m := re.match(r"^HOST NOTE:\s*(.*)$", l, re.I)):
            out.append(f"<div style='border:1px solid #F6C667;background:#FFF7E6;border-radius:8px;padding:7px 10px;margin:6px 0'><b>Host note:</b> {e(m.group(1))}</div>")
        elif (m := re.match(r"^HOST READS:\s*(.*)$", l, re.I)):
            out.append(f"<div style='border-left:4px solid #6C4AB6;padding:4px 10px;margin:6px 0;font-size:15px'><span style='font-size:10px;font-weight:800;color:#6C4AB6;letter-spacing:.08em'>READ ALOUD</span><br>{e(m.group(1))}</div>")
        elif (m := re.match(r"^HOST(?: CUE)?:\s*(.*)$", l, re.I)):
            out.append(f"<div style='margin:6px 0;font-weight:700;color:#0F6E56'>👉 {e(m.group(1))}</div>")
        elif (m := re.match(r"^(\d+)\.\s+(.*)$", l)):
            out.append(f"<div style='margin:4px 0 4px 8px'><b>{m.group(1)}.</b> {bold(m.group(2))}</div>")
        else:
            out.append(f"<div style='margin:6px 0'>{bold(l)}</div>")
    return "".join(out)


def guess_html(items: list) -> str:
    """Guess in 10 cards: 'ANSWER | clue 1 || clue 2 …' → a card per answer
    with its 10 clues (points 10 → 1); plain lines stay a numbered list."""
    e = html.escape
    if not any("|" in i for i in items):
        return "<ol class='g'>" + "".join(f"<li>{e(i)}</li>" for i in items) + "</ol>"
    out = []
    for n, it in enumerate(items, 1):
        ans, _, clues = it.partition("|")
        cl = [c.strip() for c in re.split(r"\|\|?", clues) if c.strip()]
        out.append(f"<div class='q' style='break-inside:avoid;padding:8px 0'><b>Card {n:02d} — {e(ans.strip().upper())}</b>"
                   + "<ol style='margin:4px 0 0 18px;padding:0'>" + "".join(f"<li>{e(c)} <span style='color:#999;font-size:12px'>({10 - i} pts)</span></li>" for i, c in enumerate(cl)) + "</ol></div>")
    return "".join(out)


def _render(kind: str, body: str, facts: dict) -> str:
    e = html.escape
    if kind == "score":
        teams, cats, mode = [], [], None
        for line in body.splitlines():
            l = line.strip()
            if not l:
                continue
            if l.lower().startswith("teams"):
                mode = "t"; continue
            if l.lower().startswith("categories"):
                mode = "c"; continue
            if mode == "t":
                parts = [p.strip() for p in l.split("|")]
                teams.append((parts[0], parts[1] if len(parts) > 1 else "", parts[2] if len(parts) > 2 else ""))
            elif mode == "c":
                cats.append(l)
        head = "".join(f"<th>{e(t[0])}<br><small>{e(t[1])}</small></th>" for t in teams)
        mem = "".join(f"<td style='font-size:12px'>{e(t[2])}</td>" for t in teams)
        rows = "".join(f"<tr><td class='c'>{e(c)}</td>" + "<td></td>" * len(teams) + "</tr>" for c in cats)
        return (f"<table class='sc'><tr><th class='c'>Scoring category</th>{head}</tr>"
                f"<tr><td class='c'>Team members</td>{mem}</tr>{rows}"
                f"<tr><td class='c'><b>TOTAL</b></td>" + "<td></td>" * len(teams) + "</tr></table>")
    if kind == "quiz":
        out, n = [], 0
        for line in body.splitlines():
            l = line.strip()
            if not l:
                continue
            q, _, a = l.partition("|")
            n += 1
            out.append(f"<div class='q'><b>{n}.</b> {e(q.strip())}" + (f"<div class='a'>Answer: {e(a.strip())}</div>" if a.strip() else "") + "</div>")
        return "".join(out)
    if kind == "guess":
        return guess_html([l.strip() for l in body.splitlines() if l.strip()])
    if kind == "script":
        return script_html(body)
    return f"<div class='tx'>{e(body)}</div>"


@router.get("/pack/{token}/host-docs/{hid}")
async def print_doc(token: str, hid: int):
    r = await database.fetch_one(
        """SELECT d.*, p.lead_id, p.title AS list_title FROM packaging_host_docs d JOIN packaging_lists p ON p.id = d.list_id
           WHERE p.share_token = :t AND d.id = :id""", values={"t": token, "id": hid})
    if not r:
        raise HTTPException(404, "This document isn't on this packing list any more.")
    if r["kind"] == "score" and r["lead_id"] and r["file_data"] is None:
        return await score_sheet(r["lead_id"])
    if r["file_data"] is not None:
        return Response(content=bytes(r["file_data"]), media_type=r["file_mime"] or "application/octet-stream",
                        headers={"Content-Disposition": f'inline; filename="{(r["file_name"] or "file").replace(chr(34), "")}"'})
    facts = {}
    if r["lead_id"]:
        l = await database.fetch_one("SELECT child_names, child_ages, kids_count, event_date FROM leads WHERE lead_id = :id",
                                     values={"id": r["lead_id"]})
        if l:
            facts = {"Date": l["event_date"].strftime("%d %b %Y") if l["event_date"] else "",
                     "Birthday child": (str(l["child_names"] or "").split(",")[0]).strip(),
                     "Age": str(l["child_ages"] or ""), "Kids": str(l["kids_count"] or ""), "Host": ""}
    from routers.theme_content import fill_names
    fill = await fill_names(r["lead_id"])
    e = html.escape
    fx = "".join(f"<span><b>{e(k)}:</b> {e(v) or '____________'}</span>" for k, v in facts.items())
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(r['title'])}</title><style>
body{{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;color:#1B1B1F;margin:0;padding:18px;font-size:15px}}
h1{{font-size:22px;margin:0 0 4px}} .br{{color:#D6609A;font-weight:700;letter-spacing:.08em;font-size:12px}}
.fx{{display:flex;flex-wrap:wrap;gap:6px 18px;font-size:13px;margin:8px 0 14px;padding:8px 0;border-top:2px solid #1B1B1F;border-bottom:1px solid #ccc}}
.tx{{white-space:pre-wrap;line-height:1.6}} .q{{padding:8px 0;border-bottom:1px solid #eee}} .a{{color:#1F7A5C;margin-top:3px}}
.g li{{padding:6px 0;font-size:17px;border-bottom:1px solid #eee}}
table.sc{{width:100%;border-collapse:collapse}} .sc th,.sc td{{border:1px solid #333;padding:10px 6px;text-align:center;vertical-align:middle}}
.sc td.c,.sc th.c{{text-align:left;width:26%}} .sc tr td{{height:38px}}
.pb{{position:sticky;top:0;background:#fff;padding:8px 0;margin-bottom:6px}} .pb button{{background:#D6609A;color:#fff;border:0;border-radius:10px;padding:10px 16px;font-weight:700;font-size:15px}}
@media print{{.pb{{display:none}} body{{padding:0}} @page{{margin:12mm}}}}
</style></head><body>
<div class="pb"><button onclick="history.length>1?history.back():location.href='https://www.wondershopexperiences.com/host-app.html'" style="background:#fff;color:#1F9D74;border:1px solid #1F9D74;margin-right:6px">‹ Back</button><button onclick="window.print()">🖨 Print</button></div>
<div class="br">WONDERSHOP EXPERIENCES</div><h1>{e(r['title'])}</h1><div class="fx">{fx}</div>
{_render(r['kind'], fill(r['body'] or ''), facts)}
</body></html>"""
    return HTMLResponse(page)


# ─── links on the packing list's "Host folder" items (2027-01-01, per Shruti)
# "add links here — guess in 10, quiz, scoring sheet, script … an A4 printer-
# friendly page they click and print from phone / laptop. Same for horcrux
# hunt / scavenger hunt / I spy." Content comes from the party's Party kit
# (theme + this party), the spy clues hunt, or a Host folder doc.
FOLDER_MATCH = [("guess", r"guess"), ("quiz", r"quiz"), ("score", r"scor"), ("script", r"script"),
                ("hunt", r"horcrux|scavenger|i ?spy|hunt")]


async def _party_bits(lead_id: int) -> dict:
    from routers.theme_content import match_theme, party_content, fill_names, theme_full
    th = await match_theme(lead_id)
    pc = (await party_content(lead_id))["content"]
    tc = await theme_full(th)
    fill = await fill_names(lead_id)
    from routers.theme_content import split_guess
    return fill(split_guess({"script": "\n\n".join(x for x in [tc.get("script", ""), pc.get("script", "")] if x),
            "quiz": [dict(q, set=q.get("set") or "Quiz") for q in (pc.get("quiz") or []) + (tc.get("quiz") or [])],
            "games": (tc.get("games") or []) + (pc.get("games") or [])}))


async def _hunt_for(lead_id: int) -> Optional[dict]:
    try:
        from routers.spy_clues import job_for_lead
        job = await job_for_lead(lead_id)
        if not job:
            return None
        h = json.loads(job["hunt"]) if isinstance(job["hunt"], str) else (job["hunt"] or {})
        if h.get("doing") in ("yes", "unsure") and (h.get("text") or "").strip():
            return {"text": h["text"], "notes": h.get("notes") or "", "kind": h.get("kind") or "scavenger", "teams": job["teams"]}
    except Exception:
        pass
    return None


async def folder_links(lead_id: Optional[int], list_id: int, token: str, items: list) -> dict:
    """{item_id: url} for Host folder items we have a printable page for."""
    if not items:
        return {}
    docs = await database.fetch_all("SELECT id, title, kind FROM packaging_host_docs WHERE list_id = :l", values={"l": list_id})
    bits = await _party_bits(lead_id) if lead_id else {"script": "", "quiz": [], "games": []}
    hunt = await _hunt_for(lead_id) if lead_id else None
    files = await database.fetch_all("SELECT id, title, kind, theme_key FROM kit_docs WHERE file_mime IS NOT NULL", values={})
    theme = None
    if lead_id:
        try:
            from routers.theme_content import match_theme
            theme = ((await match_theme(lead_id)) or {}).get("key")
        except Exception:
            theme = None
    have = {"script": bool(bits["script"]), "quiz": bool(bits["quiz"]),
            "guess": any(re.search(r"guess", g.get("name") or "", re.I) for g in bits["games"]),
            "score": True, "hunt": bool(hunt)}
    out = {}
    for iid, text in items:
        t = (text or "").lower()
        words = [w for w in re.findall(r"[a-z]+", t) if len(w) > 3 and w not in ("sheet", "host", "harry", "potter")]
        kf = next((f for f in files if (not f["theme_key"] or f["theme_key"] == theme)
                   and words and sum(w in f["title"].lower() for w in words) >= min(2, len(words))), None)
        if kf:
            out[iid] = f"{API_BASE}/api/pack/{token}/kit-file/{kf['id']}"; continue
        doc = next((d for d in docs if d["title"].lower() in t or t in d["title"].lower()), None)
        if doc:
            out[iid] = f"{API_BASE}/api/pack/{token}/host-docs/{doc['id']}"; continue
        for what, rx in FOLDER_MATCH:
            if re.search(rx, t):
                if have.get(what) or next((d for d in docs if d["kind"] == what), None):
                    out[iid] = f"{API_BASE}/api/pack/{token}/print/{what}"
                break
    return out


def _a4(title: str, facts: dict, body_html: str) -> HTMLResponse:
    e = html.escape
    fx = "".join(f"<span><b>{e(k)}:</b> {e(v) or '____________'}</span>" for k, v in facts.items())
    return HTMLResponse(f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)}</title><style>
@page{{size:A4;margin:14mm}}
body{{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;color:#1B1B1F;margin:0 auto;padding:18px;font-size:14px;max-width:210mm}}
h1{{font-size:22px;margin:0 0 4px}} .br{{color:#D6609A;font-weight:700;letter-spacing:.08em;font-size:12px}}
.fx{{display:flex;flex-wrap:wrap;gap:6px 18px;font-size:13px;margin:8px 0 14px;padding:8px 0;border-top:2px solid #1B1B1F;border-bottom:1px solid #ccc}}
.tx{{white-space:pre-wrap;line-height:1.6}} .q{{padding:6px 0;border-bottom:1px solid #eee;break-inside:avoid}} .a{{color:#1F7A5C;margin-top:2px}}
.g li{{padding:6px 0;font-size:16px;border-bottom:1px solid #eee;break-inside:avoid}}
.cols{{column-count:2;column-gap:10mm}}
table.sc{{width:100%;border-collapse:collapse}} .sc th,.sc td{{border:1px solid #333;padding:10px 6px;text-align:center}}
.sc td.c,.sc th.c{{text-align:left;width:26%}} .sc tr td{{height:36px}}
.pb{{position:sticky;top:0;background:#fff;padding:8px 0;margin-bottom:6px}} .pb button{{background:#D6609A;color:#fff;border:0;border-radius:10px;padding:10px 16px;font-weight:700;font-size:15px}}
.page{{page-break-after:always}}
@media print{{.pb{{display:none}} body{{padding:0}}}}
</style></head><body><div class="pb"><button onclick="history.length>1?history.back():location.href='https://www.wondershopexperiences.com/host-app.html'" style="background:#fff;color:#1F9D74;border:1px solid #1F9D74;margin-right:6px">‹ Back</button><button onclick="window.print()">🖨 Print (A4)</button></div>
<div class="br">WONDERSHOP EXPERIENCES</div><h1>{e(title)}</h1><div class="fx">{fx}</div>{body_html}</body></html>""")


@router.get("/pack/{token}/print/{what}")
async def print_what(token: str, what: str):
    lst = await database.fetch_one("SELECT id, lead_id FROM packaging_lists WHERE share_token = :t", values={"t": token})
    if not lst:
        raise HTTPException(404, "This packing list link isn't valid.")
    facts = {}
    if lst["lead_id"]:
        l = await database.fetch_one("SELECT child_names, child_ages, kids_count, event_date FROM leads WHERE lead_id = :id", values={"id": lst["lead_id"]})
        if l:
            facts = {"Date": l["event_date"].strftime("%d %b %Y") if l["event_date"] else "",
                     "Birthday child": str(l["child_names"] or "").split(",")[0].strip(), "Age": str(l["child_ages"] or ""),
                     "Kids": str(l["kids_count"] or ""), "Host": ""}
    if what == "score" and lst["lead_id"]:   # always this party's own sheet, agreed format (2027-01-01)
        return await score_sheet(lst["lead_id"])
    doc = await database.fetch_one("SELECT * FROM packaging_host_docs WHERE list_id = :l AND kind = :k AND file_data IS NULL ORDER BY id LIMIT 1",
                                   values={"l": lst["id"], "k": what})
    if doc:   # an edited copy in this list's Host folder wins
        from routers.theme_content import fill_names
        fill = await fill_names(lst["lead_id"])
        return _a4(fill(doc["title"]), facts, _render(what, fill(doc["body"] or ""), facts))
    bits = await _party_bits(lst["lead_id"]) if lst["lead_id"] else {"script": "", "quiz": [], "games": []}
    e = html.escape
    if what == "script" and bits["script"]:
        return _a4("Host script", facts, script_html(bits["script"]))
    if what == "quiz" and bits["quiz"]:
        sets = {}
        for q in bits["quiz"]:
            sets.setdefault(q.get("set") or "Quiz", []).append(q)
        def one(qs):
            o, n = [], 0
            for q in qs:
                k = q.get("kind") or "q"
                if k == "head":
                    o.append(f"<h3 style='font-size:14px;color:#6C4AB6;margin:12px 0 4px;column-span:all'>{e(q['q'])}</h3>")
                elif k == "rule":
                    o.append(f"<p style='margin:4px 0;color:#374151;column-span:all'>{e(q['q'])}</p>")
                else:
                    n += 1
                    o.append(f"<div class='q'><b>{n}. {e(q['q'])}</b>" + (f"<div class='a'>→ {e(q['a'])}</div>" if q.get("a") else "") + "</div>")
            return "".join(o)
        body = "".join(f"<h2 style='font-size:17px;margin:14px 0 6px;color:#6C4AB6'>{e(nm)}</h2><div class='cols'>{one(qs)}</div>"
                       for nm, qs in sets.items())
        return _a4("Quiz", facts, body)
    if what == "guess":
        gs = [g for g in bits["games"] if re.search(r"guess", g.get("name") or "", re.I)]
        if gs:
            body = "".join(f"<h2 style='font-size:17px;margin:14px 0 4px'>{e(g['name'])}</h2>"
                           + (f"<div class='tx' style='color:#555'>{e(g.get('how') or '')}</div>" if g.get("how") else "")
                           + guess_html(g.get("items") or []) for g in gs)
            return _a4("Guess in 10", facts, body)
    if what == "score" and lst["lead_id"]:
        return await score_sheet(lst["lead_id"])
    if what == "hunt":
        h = await _hunt_for(lst["lead_id"]) if lst["lead_id"] else None
        if h:
            title = "Horcrux hunt" if h["kind"] == "horcrux" else "Scavenger hunt"
            items = "".join(f"<li>{e(x.strip())}</li>" for x in h["text"].splitlines() if x.strip())
            return _a4(title + " — reference sheet", facts, f"<ol class='g'>{items}</ol>"
                       + (f"<h2 style='font-size:16px'>Notes</h2><div class='tx'>{e(h['notes'])}</div>" if h["notes"] else ""))
    raise HTTPException(404, "Nothing to print for this yet — add it in the Party kit / Spy clues first.")



# ─── team score sheet, unique to each party (2027-01-01, per Shruti) ──────
HP_HOUSE = {"red": "Gryffindor", "yellow": "Hufflepuff", "blue": "Ravenclaw", "green": "Slytherin"}


async def score_sheet(lead_id: int) -> HTMLResponse:
    """Teams from Spy clues / the sorting hat, children from the sorting hat
    roster, rows for what this party actually plays, header from the booking."""
    e = html.escape
    l = await database.fetch_one("SELECT * FROM leads WHERE lead_id = :id", values={"id": lead_id})
    if not l:
        raise HTTPException(404, "Party not found.")
    child = str(l["child_names"] or "").split(",")[0].strip()
    theme = f"{l['theme'] or ''}".lower()
    hp = bool(re.search(r"harry|potter|hogwarts", theme))
    # spy clues job (by booking, else date + child's name)
    from routers.spy_clues import job_for_lead
    job = await job_for_lead(lead_id)
    job = dict(job) if job else None
    hp = hp or bool(job and re.search(r"harry|potter", job.get("theme") or "", re.I))
    # teams
    teams = []   # (title, subtitle, colour, members)
    sh = await database.fetch_one("SELECT config FROM sorting_hat_events WHERE lead_id = :id", values={"id": lead_id})
    cfg = (json.loads(sh["config"]) if isinstance(sh["config"], str) else sh["config"]) if sh else {}
    if cfg and cfg.get("teams"):
        roster = cfg.get("roster") or []
        for i, t in enumerate(cfg["teams"]):
            kids = [k["name"] for k in roster if k.get("team") == i]
            nm = t.get("name") or f"Team {i + 1}"
            col = next((c for c, h in HP_HOUSE.items() if h.lower() == nm.lower()), None)
            teams.append((f"Team {col}" if col else nm, nm if col else "", t.get("color") or "#6B7280", kids))
    elif job:
        from routers.spy_clues import _team_names, colour_of
        for n in _team_names(job):
            teams.append((f"TEAM {n.upper()}", HP_HOUSE.get(n.lower(), "") if hp else "", colour_of(n)[0], []))
    else:
        for n in ("Red", "Yellow", "Blue", "Green"):
            teams.append((f"TEAM {n.upper()}", HP_HOUSE[n.lower()] if hp else "", {"Red": "#C53030", "Yellow": "#D69E2E", "Blue": "#2B6CB0", "Green": "#2F855A"}[n], []))
    host = ""
    try:
        from routers.event_team import team_rows
        host = ", ".join(r["partner"].strip() for r in await team_rows(lead_id)
                         if (r.get("category") or "").lower().startswith("host") and (r.get("partner") or "").strip())
    except Exception:
        pass
    # Shruti's sheet (Aaryahi, 2 Jan 2027) — same layout and rows for every party
    rows = ["Spy treasure hunt", "Scavenger hunt / Horcrux hunt", "Guess in 10", "Warm-up games",
            "Additional task 1", "Additional task 2", "Additional task 3", "Additional task 4", "Additional task 5",
            "Value point 1", "Value point 2", "Value point 3"]
    TC = {"red": ("#7A0A0A", "#fff"), "yellow": ("#E3A008", "#1B1B1F"), "blue": ("#0E1A3D", "#fff"), "green": ("#1B4D2E", "#fff")}
    TC.update({"gryffindor": TC["red"], "hufflepuff": TC["yellow"], "ravenclaw": TC["blue"], "slytherin": TC["green"]})
    def tcol(title, c):
        for k, v in TC.items():
            if k in title.lower():
                return v
        return (c or "#333", "#fff")
    head = "".join(f"<th style='background:{tcol(t, c)[0]};color:{tcol(t, c)[1]}'>{e(t.upper())}" + (f"<br><span class='sub'>{e(sub)}</span>" if sub else "") + "</th>"
                   for t, sub, c, _m in teams)
    n = len(teams)
    mem = "".join(f"<td class='mem'>{e(', '.join(m))}</td>" for *_x, m in teams)
    body_rows = "".join(f"<tr class='{'z' if k % 2 == 0 else ''}'><td class='c'>{e(r)}</td>" + "<td></td>" * n + "</tr>" for k, r in enumerate(rows))
    ed = l["event_date"].strftime("%d %b %Y") if l["event_date"] else ""
    age = str(l["child_ages"] or "").split(",")[0].strip()
    kids = str(l["kids_count"] or "")
    return HTMLResponse(f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Team score sheet — {e(child)}</title><style>
@page{{size:A4 landscape;margin:10mm}}
body{{font-family:Arial,Helvetica,sans-serif;color:#1B1B1F;margin:0;padding:10px;font-size:13px}}
.sheet{{width:277mm;margin:0 auto;transform-origin:top left}}
.fx .v{{white-space:nowrap}}
.pb{{padding:6px 0 10px}} .pb button{{background:#D6609A;color:#fff;border:0;border-radius:10px;padding:10px 16px;font-weight:700;font-size:15px}}
.ban{{background:#17345C;color:#fff;text-align:center;padding:8px 0 6px}} .ban b{{display:block;font-size:22px;letter-spacing:.02em}} .ban span{{color:#F6D58E;font-weight:700;font-size:13px}}
.fx{{display:flex;gap:10px;align-items:flex-end;margin:16px 0 14px;font-size:13px}}
.fx .k{{color:#17345C;font-weight:700;white-space:nowrap}} .fx .v{{border-bottom:1px solid #333;font-weight:700;font-size:15px;padding:0 8px 3px;min-width:60px}}
table{{width:100%;border-collapse:collapse;table-layout:fixed}} th,td{{border:1px solid #B8C2D3;padding:7px 8px;font-size:14px}}
th{{font-size:15px;text-align:center}} th .sub{{font-size:13px}} th.c{{background:#17345C;color:#fff;text-align:left;width:26%}}
td.c{{text-align:left}} tr.z td{{background:#F1F4F9}} td.mem{{font-size:11px;text-align:center;background:#EEF1F6}}
tr.mr td.c{{font-style:italic;color:#555;background:#EEF1F6}} tr.neg td.c{{color:#B42318;font-weight:700}}
tr.tot td{{border-top:2px solid #333;border-bottom:2px solid #333;height:30px}} tr.tot td.c{{background:#17345C;color:#fff;font-weight:700;font-size:16px}} tr.tot td:not(.c){{background:#FBE3B5}}
.note{{font-style:italic;font-size:12px;color:#555;margin-top:8px}} .ig{{text-align:center;font-weight:700;color:#17345C;margin-top:8px}}
@media print{{.sheet{{transform:none!important;width:auto}} .pb{{display:none}} body{{padding:0}} tr.z td,td.mem,tr.mr td.c,th,.ban,tr.tot td{{-webkit-print-color-adjust:exact;print-color-adjust:exact}}}}
</style></head><body><div class="pb"><button onclick="history.length>1?history.back():location.href='https://www.wondershopexperiences.com/host-app.html'" style="background:#fff;color:#1F9D74;border:1px solid #1F9D74;margin-right:6px">‹ Back</button><button onclick="window.print()">🖨 Print (A4 landscape)</button></div>
<div class="sheet" id="sheet"><div class="ban"><b>WONDERSHOP SPY ACADEMY</b><span>TEAM SCORE SHEET</span></div>
<div class="fx"><span class="k">DATE:</span><span class="v">{e(ed)}</span><span class="k">BIRTHDAY CHILD:</span><span class="v" style="flex:1">{e(child.split(' ')[0])}</span>
<span class="k">AGE:</span><span class="v">{e(age)}</span><span class="k"># KIDS:</span><span class="v">{e(kids)}</span><span class="k">HOST NAME:</span><span class="v" style="min-width:120px">{e(host)}</span></div>
<table><tr><th class="c">SCORING CATEGORY</th>{head}</tr>
<tr class="mr"><td class="c">Team members</td>{mem}</tr>{body_rows}
<tr class="neg z"><td class="c">Negative points</td>{"<td></td>" * n}</tr>
<tr class="tot"><td class="c">TOTAL SCORE</td>{"<td></td>" * n}</tr></table>
<div class="note">Enter points for each team. Record negative points as minus values (e.g. -5).</div>
<div class="ig">@wondershop.experiences</div></div>
<script>/* always landscape A4: shrink the page to fit a narrow (phone) screen */
function fit(){{var s=document.getElementById('sheet'),w=s.offsetWidth,a=window.innerWidth-20;var k=Math.min(1,a/w);s.style.transform=k<1?'scale('+k+')':'';s.style.marginBottom=k<1?(-(1-k)*s.offsetHeight)+'px':'';s.style.marginLeft=k<1?'0':'auto';}}
window.addEventListener('resize',fit);window.addEventListener('load',fit);
window.addEventListener('beforeprint',function(){{var s=document.getElementById('sheet');s.style.transform='';s.style.marginBottom='';}});window.addEventListener('afterprint',fit);</script></body></html>""")


def _j_obj(v) -> dict:
    if not v:
        return {}
    if isinstance(v, dict):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return {}
