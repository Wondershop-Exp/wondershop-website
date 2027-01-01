"""
Host app content — 2027-01-01, per Shruti: "a page for the event/theme, like
for harry potter/spy/cricket/under the sea to add in this content (mobile
friendly) and then also an option in the ops sheet in case I need to add any
more questions etc. The event brief also should be edited in the ops sheet."

  theme_content       per theme: storyline, script, quiz [{q,a}], games
                      [{name, how, items[]}]; match_words pick the theme for a
                      booking (its theme + activities).
  party_host_content  per booking: extra quiz questions / games / script
                      notes added on top of the theme's, plus the host brief.

  GET  /api/admin/theme-content                 themes
  GET  /api/admin/theme-content/{key}           one theme
  POST /api/admin/theme-content/{key}           save (creates a new theme)
  GET  /api/admin/party-host-content/{lead_id}  the party's theme + extras
  POST /api/admin/party-host-content/{lead_id}  save extras / brief / theme
Page: theme-content.html (themes) · theme-content.html?lead=ID (one party,
linked from the ops sheet). Migration 105.
"""
import json
import re
from typing import Optional

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from database import database
from routers.admin import _require_admin, _to_ist_str

router = APIRouter()


def _admin(pw):
    if _require_admin(pw) != "admin":
        raise HTTPException(status_code=403, detail="Admins only.")


def _j(v, d):
    if v is None:
        return d
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return d


def _s(v, n) -> str:
    return str(v or "").strip()[:n]


def clean(c: dict, party: bool = False) -> dict:
    c = c if isinstance(c, dict) else {}
    out = {
        "storyline": _s(c.get("storyline"), 20000),
        "script": _s(c.get("script"), 20000),
        "quiz": [{"q": _s(x.get("q"), 300), "a": _s(x.get("a"), 200)} for x in (c.get("quiz") or [])[:200]
                 if isinstance(x, dict) and _s(x.get("q"), 300)],
        "games": [{"name": _s(g.get("name"), 80), "how": _s(g.get("how"), 2000),
                   "items": [_s(i, 200) for i in (g.get("items") or [])[:300] if _s(i, 200)]}
                  for g in (c.get("games") or [])[:30] if isinstance(g, dict) and _s(g.get("name"), 80)],
    }
    if party:
        out["brief"] = _s(c.get("brief"), 5000)
    return out


class ThemeIn(BaseModel):
    title: str
    match_words: Optional[str] = ""
    content: dict = {}
    changed_by: Optional[str] = None


class PartyIn(BaseModel):
    theme_key: Optional[str] = None
    content: dict = {}
    changed_by: Optional[str] = None


def _row(r) -> dict:
    return {"key": r["key"], "title": r["title"], "match_words": r["match_words"] or "",
            "content": clean(_j(r["content"], {})), "updated_at": _to_ist_str(r["updated_at"]), "updated_by": r["updated_by"]}


@router.get("/admin/theme-content")
async def themes(x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    rows = await database.fetch_all("SELECT * FROM theme_content ORDER BY title")
    out = []
    for r in rows:
        c = await theme_full({"key": r["key"], "title": r["title"], "content": clean(_j(r["content"], {}))})
        out.append({"key": r["key"], "title": r["title"], "match_words": r["match_words"] or "",
                    "counts": {"storyline": bool(c["storyline"]), "script": bool(c["script"]),
                               "quiz": len(c["quiz"]), "games": len(c["games"])},
                    "updated_at": _to_ist_str(r["updated_at"])})
    return {"themes": out}


@router.get("/admin/theme-content/{key}")
async def theme(key: str, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    r = await database.fetch_one("SELECT * FROM theme_content WHERE key = :k", values={"k": key})
    if not r:
        raise HTTPException(status_code=404, detail="Theme not found.")
    out = _row(r)
    keys = {_norm_t(out["key"]), _norm_t(out["title"])}
    docs = await database.fetch_all("SELECT id, title, kind, theme_key FROM kit_docs ORDER BY id")
    out["docs"] = [{"id": d["id"], "title": d["title"], "kind": d["kind"]} for d in docs
                   if _norm_t(d["theme_key"]) and any(k and (k in _norm_t(d["theme_key"]) or _norm_t(d["theme_key"]) in k) for k in keys)]
    return out


@router.post("/admin/theme-content/{key}")
async def save_theme(key: str, body: ThemeIn, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    key = re.sub(r"[^a-z0-9-]+", "-", key.lower()).strip("-")[:40]
    if not key or not body.title.strip():
        raise HTTPException(status_code=400, detail="Give the theme a name.")
    await database.execute(
        """INSERT INTO theme_content (key, title, match_words, content, updated_by, updated_at)
           VALUES (:k, :t, :m, CAST(:c AS JSONB), :by, NOW())
           ON CONFLICT (key) DO UPDATE SET title = EXCLUDED.title, match_words = EXCLUDED.match_words,
               content = EXCLUDED.content, updated_by = EXCLUDED.updated_by, updated_at = NOW()""",
        values={"k": key, "t": _s(body.title, 80), "m": _s(body.match_words, 200),
                "c": json.dumps(clean(body.content)), "by": _s(body.changed_by, 80) or None})
    return await theme(key, x_admin_password)


async def match_theme(lead_id: int) -> Optional[dict]:
    """The theme for a booking: the one chosen on the party, else the first
    whose match words appear in the booking's theme / activities / title."""
    p = await database.fetch_one("SELECT theme_key FROM party_host_content WHERE lead_id = :id", values={"id": lead_id})
    if p and p["theme_key"]:
        r = await database.fetch_one("SELECT * FROM theme_content WHERE key = :k", values={"k": p["theme_key"]})
        if r:
            return _row(r)
    lead = await database.fetch_one(
        """SELECT l.theme, COALESCE((SELECT o.customer_choice_override FROM booking_field_overrides o
                  WHERE o.lead_id = l.lead_id AND o.field_key = 'svc_activities' LIMIT 1), '') AS acts,
                  COALESCE((SELECT o.customer_choice_override FROM booking_field_overrides o
                  WHERE o.lead_id = l.lead_id AND o.field_key = 'theme' LIMIT 1), '') AS theme2,
                  EXISTS (SELECT 1 FROM spy_clue_jobs j WHERE j.lead_id = l.lead_id) AS spyjob
           FROM leads l WHERE l.lead_id = :id""", values={"id": lead_id})
    if not lead:
        return None
    blob = f"{lead['theme'] or ''} {lead['theme2'] or ''} {lead['acts'] or ''} {'spy' if lead['spyjob'] else ''}".lower()
    rows = await database.fetch_all("SELECT * FROM theme_content ORDER BY title")
    # Harry Potter spy → Harry Potter first (its own story), spy otherwise
    rows = sorted(rows, key=lambda r: 0 if r["key"] == "harry-potter" else 1)
    for r in rows:
        words = [w.strip().lower() for w in (r["match_words"] or "").split(",") if w.strip()]
        if any(w in blob for w in words):
            return _row(r)
    return None


async def party_content(lead_id: int) -> dict:
    p = await database.fetch_one("SELECT * FROM party_host_content WHERE lead_id = :id", values={"id": lead_id})
    return {"theme_key": p["theme_key"] if p else None, "content": clean(_j(p["content"], {}) if p else {}, party=True),
            "updated_at": _to_ist_str(p["updated_at"]) if p else None, "updated_by": p["updated_by"] if p else None}


@router.get("/admin/party-host-content/{lead_id}")
async def get_party(lead_id: int, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    th = await match_theme(lead_id)
    all_t = await database.fetch_all("SELECT key, title FROM theme_content ORDER BY title")
    lead = await database.fetch_one("SELECT child_names, event_date FROM leads WHERE lead_id = :id", values={"id": lead_id})
    child = (str(lead["child_names"] or "").split(",")[0] or "").strip().split(" ")[0].title() if lead else ""
    return {"lead_id": lead_id, "title": (f"{child}'s party" if child else "Party") + f" · #{lead_id}",
            "theme": th, "themes": [{"key": r["key"], "title": r["title"]} for r in all_t],
            **(await party_content(lead_id))}


@router.post("/admin/party-host-content/{lead_id}")
async def save_party(lead_id: int, body: PartyIn, x_admin_password: Optional[str] = Header(None)):
    _admin(x_admin_password)
    await database.execute(
        """INSERT INTO party_host_content (lead_id, theme_key, content, updated_by, updated_at)
           VALUES (:id, :t, CAST(:c AS JSONB), :by, NOW())
           ON CONFLICT (lead_id) DO UPDATE SET theme_key = EXCLUDED.theme_key, content = EXCLUDED.content,
               updated_by = EXCLUDED.updated_by, updated_at = NOW()""",
        values={"id": lead_id, "t": _s(body.theme_key, 40) or None, "c": json.dumps(clean(body.content, party=True)),
                "by": _s(body.changed_by, 80) or None})
    return await get_party(lead_id, x_admin_password)



# ─── names in default scripts (2027-01-01, per Shruti) ────────────────────
PLACEHOLDERS = ("<birthday child>", "<client name>")


async def fill_names(lead_id: Optional[int]):
    """A function that puts this party's child / client names in place of
    <birthday child> and <client name>."""
    child = client = ""
    if lead_id:
        r = await database.fetch_one("SELECT child_names, parent_name FROM leads WHERE lead_id = :id", values={"id": lead_id})
        if r:
            child = " & ".join(n.strip().split(" ")[0].title() for n in str(r["child_names"] or "").split(",") if n.strip())
            client = str(r["parent_name"] or "").strip().split(" ")[0].title()

    def fill(v):
        if isinstance(v, str):
            return v.replace("<birthday child>", child or "the birthday child").replace("<client name>", client or "our host parent")
        if isinstance(v, list):
            return [fill(x) for x in v]
        if isinstance(v, dict):
            return {k: fill(x) for k, x in v.items()}
        return v
    return fill



# ─── library documents belong to their theme (2027-01-01, per Shruti —
# "why the docs are not showing up in harry potter?") ─────────────────────
def _norm_t(v: str) -> str:
    return re.sub(r"[^a-z]", "", (v or "").lower())


async def theme_docs(th: Optional[dict]) -> dict:
    """Party kit documents tagged with this theme (by key or name, e.g.
    'harry-potter', 'Harry Potter', 'Indian Defence' → defence) as content."""
    out = {"script": "", "quiz": [], "games": []}
    if not th:
        return out
    keys = {_norm_t(th.get("key")), _norm_t(th.get("title"))}
    try:
        rows = await database.fetch_all("SELECT title, kind, theme_key, body FROM kit_docs WHERE file_mime IS NULL ORDER BY id")
    except Exception:
        rows = await database.fetch_all("SELECT title, kind, theme_key, body FROM kit_docs ORDER BY id")
    for r in rows:
        tk = _norm_t(r["theme_key"])
        if not tk or not any(k and (k in tk or tk in k) for k in keys):
            continue
        lines = [l.strip() for l in (r["body"] or "").splitlines() if l.strip()]
        if r["kind"] == "script":
            out["script"] += ("\n\n" if out["script"] else "") + (r["body"] or "")
        elif r["kind"] == "quiz" and sum(l.count("|") >= 2 for l in lines) > len(lines) / 2:
            out["games"].append({"name": "Guess in 10", "how": "", "items": lines})
        elif r["kind"] == "quiz":
            for l in lines:
                q, _, a = l.partition("|")
                out["quiz"].append({"q": q.strip(), "a": a.strip(), "set": r["title"]})   # each quiz doc its own set
        elif r["kind"] == "guess":
            out["games"].append({"name": r["title"], "how": "", "items": lines})
    return out


async def theme_full(th: Optional[dict]) -> dict:
    """The theme's own content + its library documents."""
    tc = dict((th or {}).get("content") or {})
    d = await theme_docs(th)
    return {"storyline": tc.get("storyline", ""),
            "script": "\n\n".join(x for x in [tc.get("script", ""), d["script"]] if x),
            "quiz": (tc.get("quiz") or []) + d["quiz"],
            "games": (tc.get("games") or []) + d["games"]}



GUESS_RULES = ("The host reads one clue at a time, starting with clue 1.\n"
               "After each clue, a team may make one guess. Stop as soon as a team gets it right.\n"
               "Points: clue 1 = 10, clue 2 = 9 … clue 10 = 1. The earlier they guess, the more they earn.\n"
               "If nobody guesses after clue 10, reveal the answer.")


def split_guess(c: dict) -> dict:
    """Guess in 10 cards saved as quiz questions ("HEDWIG | clue | clue …")
    move into a Guess in 10 game (2027-01-01, per Shruti)."""
    quiz, cards = [], []
    for q in c.get("quiz") or []:
        a = q.get("a") or ""
        if a.count("|") >= 2:
            cards.append(f"{q.get('q', '').strip()} | " + " || ".join(x.strip() for x in re.split(r"\|\|?", a) if x.strip()))
        else:
            quiz.append(q)
    games = list(c.get("games") or [])
    if cards:
        g = next((x for x in games if re.search(r"guess", x.get("name") or "", re.I)), None)
        if g:
            have = {i.split("|")[0].strip().lower() for i in g.get("items") or []}
            g["items"] = list(g.get("items") or []) + [x for x in cards if x.split("|")[0].strip().lower() not in have]
        else:
            games.insert(0, {"name": "Guess in 10", "how": GUESS_RULES, "items": cards})
    games = merge_guess(games)
    for g in games:
        if re.search(r"guess", g.get("name") or "", re.I) and (not (g.get("how") or "").strip() or len(g.get("how") or "") < 40):
            g["how"] = GUESS_RULES
    return dict(c, quiz=dedupe_quiz_sets(normalize_quiz(quiz)), games=games)



def normalize_quiz(quiz: list) -> list:
    """Quiz text pasted as is (2027-01-01, per Shruti — "everything seems like
    a question"): "ANSWER: x" lines go under their question, "HOST READS:" and
    numbering are dropped, A/B/C options join the question, CAPITAL lines are
    headings and "How to play: …" lines are rules. Items get kind q/head/rule."""
    out = []
    last = None
    for e in quiz or []:
        q, a, st = (e.get("q") or "").strip(), (e.get("a") or "").strip(), e.get("set")
        full = q + (f" | {a}" if a else "")
        t = re.sub(r"^\d+[.)]\s*", "", q).strip()
        m = re.match(r"^answer\s*[:\-]\s*(.*)$", t, re.I)
        if m and last is not None and last.get("set") == st:
            last["a"] = (m.group(1) + (f" | {a}" if a else "")).strip(); continue
        if re.match(r"^[A-D][.)]\s", t) and last is not None and last.get("set") == st:
            last["q"] += f" ({full.strip()})"; continue
        t = re.sub(r"^host reads\s*:\s*", "", t, flags=re.I)
        if (not a or re.fullmatch(r"\d+", a)) and len(t) < 70 and "?" not in t and t.upper() == t and re.search(r"[A-Z]", t):
            out.append({"kind": "head", "q": t + (f" · {a}" if a else ""), "set": st}); last = None; continue
        if not a and len(t) < 70 and "?" not in t and t.upper() == t and re.search(r"[A-Z]", t):
            out.append({"kind": "head", "q": t.replace(" | ", " · "), "set": st}); last = None; continue
        if not a and re.match(r"^[A-Za-z][^:?]{2,30}:\s", t) and len(t) > 40:
            out.append({"kind": "rule", "q": t, "set": st}); last = None; continue
        item = {"kind": "q", "q": t, "a": a, "set": st}
        out.append(item); last = item
    for it in out:   # lines that never got an answer and aren't questions
        if it["kind"] == "q" and not it.get("a") and "?" not in it["q"]:
            it["kind"] = "head" if len(it["q"]) < 60 else "rule"
    return out



def parse_guess_lines(items: list) -> list:
    """Guess in 10 pasted line by line ("CARD 01 | HEDWIG", "01", "clue", …)
    → "HEDWIG | clue || clue …" cards. Already-made cards are kept."""
    if sum("||" in i or i.count("|") >= 2 for i in items) >= len(items) / 2:
        return items
    cards, cur = [], None
    for it in items:
        t = (it or "").strip()
        m = re.match(r"^card\s*\d+\s*[|:\-–]\s*(.+)$", t, re.I) \
            or re.match(r"^(?:\d+[.)]\s*)?answer\s*[:\-–]\s*(.+)$", t, re.I)   # "1. Answer: Virat Kohli" (2027-01-01, #1369)
        if m:
            cur = [m.group(1).strip(), []]; cards.append(cur); continue
        if cur is None or re.fullmatch(r"\d{1,2}", t):
            continue
        t = re.sub(r"^(?:\d{1,2}[.)]?\s+|[-•*–]\s*)", "", t)
        if t and len(cur[1]) < 10:
            cur[1].append(t)
    return [f"{a} | " + " || ".join(c) for a, c in cards if c] or items


def split_run_on(item: str) -> str:
    """A card whose clues came as one run of sentences ("ANSWER | I am x. I
    belong y. …") → one clue per sentence (2027-01-01, per Shruti)."""
    if "|" not in item:
        return item
    ans, _, rest = item.partition("|")
    parts = [c.strip() for c in re.split(r"\|\|?", rest) if c.strip()]
    if len(parts) == 1:
        sents = [x.strip() for x in re.split(r"(?<=[.!?])\s+(?=[A-Z])", parts[0]) if x.strip()]
        if len(sents) >= 3:
            parts = sents
    return f"{ans.strip()} | " + " || ".join(parts)


def merge_guess(games: list) -> list:
    """One Guess in 10 game: every Guess in 10 source merged, each answer once
    (2027-01-01, per Shruti — "duplicate guess in 10")."""
    out, g10, seen = [], None, set()
    for g in games:
        if not re.search(r"guess", g.get("name") or "", re.I):
            out.append(g); continue
        items = [split_run_on(i) for i in parse_guess_lines(list(g.get("items") or []))]
        if g10 is None:
            g10 = {"name": "Guess in 10", "how": g.get("how") or "", "items": []}
            out.append(g10)
        if not g10["how"] and g.get("how"):
            g10["how"] = g["how"]
        for it in items:
            k = re.sub(r"[^a-z0-9]", "", it.split("|")[0].lower())
            if "|" in it and k and k not in seen:
                seen.add(k); g10["items"].append(it)
    return out



def dedupe_quiz_sets(quiz: list) -> list:
    """Two quiz sets with mostly the same answers are one quiz (2027-01-01, per
    Shruti — "spell duel and quiz are the same"): keep the one from the
    library (named), drop the copy."""
    sets, order = {}, []
    for q in quiz:
        n = q.get("set") or "Quiz"
        if n not in sets:
            sets[n] = []; order.append(n)
        sets[n].append(q)
    ans = {n: {re.sub(r"[^a-z]", "", (q.get("a") or "").lower()) for q in qs if q.get("a")} - {""} for n, qs in sets.items()}
    drop = set()
    for i, a in enumerate(order):
        for b in order[i + 1:]:
            if a in drop or b in drop or not ans[a] or not ans[b]:
                continue
            if len(ans[a] & ans[b]) >= 0.6 * min(len(ans[a]), len(ans[b])):
                drop.add(a if a == "Quiz" else b)   # keep the named (library) set
    return [q for q in quiz if (q.get("set") or "Quiz") not in drop]
