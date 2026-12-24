"""
Team training portal — 2026-12-24, per Shruti:

  "I imagine harry potter to be like an internal page, password protected
  (6 digit code), which will be shared with the volunteers who are doing the
  harry potter event. we can revoke the access from the volunteers at any
  point of time ... each section will be access controlled, example - the
  venue recce form won't be accessible to contract volunteers".

How it works
  * One 6-digit code per PERSON (not per event), so one volunteer can be
    switched off without touching anyone else. A code has a role and the
    modules it opens, and can expire on a date.
      staff      everything
      host       host sections (script, quizzes, scoring) + volunteer ones
      volunteer  contract volunteers: only sections marked for volunteers
  * Guide content lives in training_modules (JSON), never in the website
    code: every file in the repo, backend/ included, is served publicly by
    the website. Each section of a module lists the roles that may see it,
    and this API leaves the others out, so they never reach a volunteer's
    phone at all.
  * The admin password also opens every module (as staff), for previewing.

Public (rate-limited in security.py, wrong codes count per IP):
  POST /api/training/login              {code} -> name, role, modules
  GET  /api/training/module/{key}       X-Training-Code -> the module, filtered by role
Admin only (not in security.SALES_ALLOWED):
  GET    /api/admin/training/codes                  list
  POST   /api/admin/training/codes                  create {person_name, phone, role, modules, expires_on, note}
  POST   /api/admin/training/codes/{id}             change role / modules / expiry / note
  POST   /api/admin/training/codes/{id}/revoke      switch off   ({"restore": true} to switch back on)
  POST   /api/admin/training/codes/{id}/new-code    give the person a fresh code (old one stops working)
  DELETE /api/admin/training/codes/{id}             delete
  GET    /api/admin/training/modules                list modules
  GET    /api/admin/training/modules/{key}          full module JSON (download / backup)
  POST   /api/admin/training/modules                import / replace a module {content}
  DELETE /api/admin/training/modules/{key}          remove a module
"""
import json
import logging
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel

from database import database
from routers.admin import _require_admin, _to_ist_str
from security import password_role

logger = logging.getLogger(__name__)
router = APIRouter()
IST = timezone(timedelta(hours=5, minutes=30))

ROLES = {"staff": "Staff (full access)", "host": "Host", "volunteer": "Contract volunteer"}
# Sections may also be marked for these extra groups; who belongs to which:
ROLE_SEES = {"staff": {"staff", "host", "volunteer"}, "host": {"host", "volunteer"}, "volunteer": {"volunteer"}}

_fails: Dict[str, list] = {}
MAX_FAILS, WINDOW = 8, 15 * 60


def _ip(request: Request) -> str:
    return (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0].strip()


def _admin_only(pw):
    if _require_admin(pw) != "admin":
        raise HTTPException(403, "Admin only")


def _j(v, default):
    if v is None:
        return default
    return json.loads(v) if isinstance(v, str) else v


def _today() -> date:
    return datetime.now(IST).date()


async def _check_code(request: Request, code: str) -> dict:
    ip = _ip(request)
    n, t0 = _fails.get(ip, [0, time.time()])
    if time.time() - t0 > WINDOW:
        n, t0 = 0, time.time()
    if n >= MAX_FAILS:
        raise HTTPException(429, "Too many wrong codes. Please wait 15 minutes and try again.")
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    row = await database.fetch_one("SELECT * FROM training_codes WHERE code = :c", values={"c": code}) if len(code) == 6 else None
    if not row or row["revoked_at"] or (row["expires_on"] and row["expires_on"] < _today()):
        _fails[ip] = [n + 1, t0]
        if row and row["revoked_at"]:
            raise HTTPException(403, "This code has been switched off. Please ask the Wondershop team for a new one.")
        if row and row["expires_on"] and row["expires_on"] < _today():
            raise HTTPException(403, "This code has expired. Please ask the Wondershop team for a new one.")
        raise HTTPException(401, "That code isn't right. Please check the 6 digits and try again.")
    _fails.pop(ip, None)
    return dict(row)


async def _who(request: Request, code: Optional[str], admin_pw: Optional[str]) -> dict:
    """The person asking: a training code, or the admin login (as staff)."""
    if admin_pw and password_role(admin_pw) == "admin":
        return {"id": None, "person_name": "Admin preview", "role": "staff", "modules": ["*"]}
    if not code:
        raise HTTPException(401, "Please enter your 6-digit code.")
    return await _check_code(request, code)


def _allowed(person: dict, key: str) -> bool:
    mods = _j(person.get("modules"), [])
    return person["role"] == "staff" or "*" in mods or key in mods


def _filter(content: dict, role: str) -> dict:
    sees = ROLE_SEES.get(role, {"volunteer"})
    out = dict(content)
    out["sections"] = [s for s in content.get("sections", []) if sees & set(s.get("roles") or ["staff"])]
    return out


# ─── public ────────────────────────────────────────────────────────────────

class LoginIn(BaseModel):
    code: str


@router.post("/training/login")
async def login(body: LoginIn, request: Request):
    p = await _check_code(request, body.code)
    await database.execute("UPDATE training_codes SET last_used_at = NOW(), uses = uses + 1 WHERE id = :id", values={"id": p["id"]})
    rows = await database.fetch_all("SELECT key, title, content FROM training_modules ORDER BY title")
    mods = [{"key": r["key"], "title": r["title"], "subtitle": (_j(r["content"], {}) or {}).get("subtitle"),
             "icon": (_j(r["content"], {}) or {}).get("icon")} for r in rows if _allowed(p, r["key"])]
    return {"name": p["person_name"], "role": p["role"], "role_label": ROLES.get(p["role"], p["role"]), "modules": mods,
            "expires_on": p["expires_on"].isoformat() if p["expires_on"] else None}


@router.get("/training/module/{key}")
async def get_module(key: str, request: Request, x_training_code: Optional[str] = Header(None),
                     x_admin_password: Optional[str] = Header(None)):
    p = await _who(request, x_training_code, x_admin_password)
    if not _allowed(p, key):
        raise HTTPException(403, "Your code doesn't open this guide. Please ask the Wondershop team.")
    row = await database.fetch_one("SELECT key, title, content, updated_at FROM training_modules WHERE key = :k", values={"k": key})
    if not row:
        raise HTTPException(404, "This guide isn't available yet.")
    return {"module": _filter(_j(row["content"], {}), p["role"]), "role": p["role"], "name": p["person_name"],
            "updated_at": _to_ist_str(row["updated_at"])}


# ─── admin: codes ──────────────────────────────────────────────────────────

async def _new_code() -> str:
    for _ in range(50):
        c = f"{secrets.randbelow(900000) + 100000}"
        if not await database.fetch_val("SELECT 1 FROM training_codes WHERE code = :c", values={"c": c}):
            return c
    raise HTTPException(500, "Couldn't make a new code, please try again.")


def _code_out(r) -> dict:
    exp = r["expires_on"]
    state = "revoked" if r["revoked_at"] else ("expired" if exp and exp < _today() else "active")
    return {"id": r["id"], "code": r["code"], "person_name": r["person_name"], "phone": r["phone"], "role": r["role"],
            "role_label": ROLES.get(r["role"], r["role"]), "modules": _j(r["modules"], []), "note": r["note"],
            "expires_on": exp.isoformat() if exp else None, "state": state,
            "revoked_at": _to_ist_str(r["revoked_at"]), "created_at": _to_ist_str(r["created_at"]),
            "created_by": r["created_by"], "last_used_at": _to_ist_str(r["last_used_at"]), "uses": r["uses"]}


class CodeIn(BaseModel):
    person_name: Optional[str] = None
    phone: Optional[str] = None
    role: Optional[str] = None
    modules: Optional[List[str]] = None
    expires_on: Optional[str] = None     # YYYY-MM-DD, "" = never
    note: Optional[str] = None
    changed_by: str = ""


def _clean_code_in(b: CodeIn) -> dict:
    out: Dict[str, Any] = {}
    if b.person_name is not None:
        if not b.person_name.strip():
            raise HTTPException(400, "Please enter the person's name.")
        out["person_name"] = b.person_name.strip()[:80]
    if b.phone is not None:
        out["phone"] = "".join(ch for ch in b.phone if ch.isdigit() or ch == "+")[:16] or None
    if b.role is not None:
        if b.role not in ROLES:
            raise HTTPException(400, "Unknown role.")
        out["role"] = b.role
    if b.modules is not None:
        out["modules"] = json.dumps([str(m)[:60] for m in b.modules][:30])
    if b.expires_on is not None:
        try:
            out["expires_on"] = date.fromisoformat(b.expires_on) if b.expires_on.strip() else None
        except ValueError:
            raise HTTPException(400, "Expiry date should look like 2027-01-31.")
    if b.note is not None:
        out["note"] = b.note.strip()[:300] or None
    return out


@router.get("/admin/training/codes")
async def list_codes(x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    rows = await database.fetch_all("SELECT * FROM training_codes ORDER BY (revoked_at IS NOT NULL), created_at DESC")
    return {"codes": [_code_out(r) for r in rows], "roles": [{"key": k, "label": v} for k, v in ROLES.items()]}


@router.post("/admin/training/codes")
async def create_code(body: CodeIn, x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    v = _clean_code_in(body)
    if "person_name" not in v:
        raise HTTPException(400, "Please enter the person's name.")
    v.setdefault("role", "volunteer")
    v.setdefault("modules", "[]")
    code = await _new_code()
    row = await database.fetch_one(
        """INSERT INTO training_codes (code, person_name, phone, role, modules, expires_on, note, created_by)
           VALUES (:code, :person_name, :phone, :role, CAST(:modules AS JSONB), :expires_on, :note, :by) RETURNING *""",
        values={"code": code, "person_name": v["person_name"], "phone": v.get("phone"), "role": v["role"],
                "modules": v["modules"], "expires_on": v.get("expires_on"), "note": v.get("note"),
                "by": (body.changed_by or "")[:80] or None})
    return {"code": _code_out(row)}


@router.post("/admin/training/codes/{cid}")
async def update_code(cid: int, body: CodeIn, x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    v = _clean_code_in(body)
    if v:
        sets = ", ".join(f"{k} = CAST(:{k} AS JSONB)" if k == "modules" else f"{k} = :{k}" for k in v)
        await database.execute(f"UPDATE training_codes SET {sets} WHERE id = :id", values={**v, "id": cid})
    row = await database.fetch_one("SELECT * FROM training_codes WHERE id = :id", values={"id": cid})
    if not row:
        raise HTTPException(404, "Code not found.")
    return {"code": _code_out(row)}


class RevokeIn(BaseModel):
    restore: bool = False


@router.post("/admin/training/codes/{cid}/revoke")
async def revoke(cid: int, body: RevokeIn, x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    await database.execute("UPDATE training_codes SET revoked_at = " + ("NULL" if body.restore else "NOW()") + " WHERE id = :id",
                           values={"id": cid})
    row = await database.fetch_one("SELECT * FROM training_codes WHERE id = :id", values={"id": cid})
    if not row:
        raise HTTPException(404, "Code not found.")
    return {"code": _code_out(row)}


@router.post("/admin/training/codes/{cid}/new-code")
async def renew(cid: int, x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    await database.execute("UPDATE training_codes SET code = :c, revoked_at = NULL WHERE id = :id",
                           values={"c": await _new_code(), "id": cid})
    row = await database.fetch_one("SELECT * FROM training_codes WHERE id = :id", values={"id": cid})
    if not row:
        raise HTTPException(404, "Code not found.")
    return {"code": _code_out(row)}


@router.delete("/admin/training/codes/{cid}")
async def delete_code(cid: int, x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    await database.execute("DELETE FROM training_codes WHERE id = :id", values={"id": cid})
    return {"success": True}


# ─── admin: modules ────────────────────────────────────────────────────────

@router.get("/admin/training/modules")
async def list_modules(x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    rows = await database.fetch_all("SELECT key, title, content, updated_at, updated_by FROM training_modules ORDER BY title")
    out = []
    for r in rows:
        c = _j(r["content"], {})
        secs = c.get("sections", [])
        out.append({"key": r["key"], "title": r["title"], "subtitle": c.get("subtitle"), "sections": len(secs),
                    "by_role": {k: len(_filter(c, k)["sections"]) for k in ROLES},
                    "updated_at": _to_ist_str(r["updated_at"]), "updated_by": r["updated_by"]})
    return {"modules": out}


@router.get("/admin/training/modules/{key}")
async def module_json(key: str, x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    row = await database.fetch_one("SELECT content FROM training_modules WHERE key = :k", values={"k": key})
    if not row:
        raise HTTPException(404, "Module not found.")
    return _j(row["content"], {})


class ModuleIn(BaseModel):
    content: Dict[str, Any]
    changed_by: str = ""


@router.post("/admin/training/modules")
async def import_module(body: ModuleIn, x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    c = body.content
    key, title = str(c.get("key") or "").strip(), str(c.get("title") or "").strip()
    if not key or not title or not isinstance(c.get("sections"), list):
        raise HTTPException(400, "That file doesn't look like a training module (needs key, title and sections).")
    for s in c["sections"]:
        if not isinstance(s, dict) or not s.get("id") or not s.get("type"):
            raise HTTPException(400, "Every section needs an id and a type.")
        bad = set(s.get("roles") or []) - set(ROLES)
        if bad:
            raise HTTPException(400, f"Section '{s.get('id')}' has an unknown role: {', '.join(sorted(bad))}.")
    raw = json.dumps(c)
    if len(raw) > 3_000_000:
        raise HTTPException(413, "That module is too large.")
    await database.execute(
        """INSERT INTO training_modules (key, title, content, updated_at, updated_by) VALUES (:k, :t, CAST(:c AS JSONB), NOW(), :by)
           ON CONFLICT (key) DO UPDATE SET title = EXCLUDED.title, content = EXCLUDED.content, updated_at = NOW(), updated_by = EXCLUDED.updated_by""",
        values={"k": key[:60], "t": title[:120], "c": raw, "by": (body.changed_by or "")[:80] or None})
    logger.info(f"Training module '{key}' imported ({len(c['sections'])} sections)")
    return {"success": True, "key": key, "sections": len(c["sections"])}


@router.delete("/admin/training/modules/{key}")
async def delete_module(key: str, x_admin_password: Optional[str] = Header(None)):
    _admin_only(x_admin_password)
    await database.execute("DELETE FROM training_modules WHERE key = :k", values={"k": key})
    return {"success": True}
