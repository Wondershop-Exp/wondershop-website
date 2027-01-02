"""
Pending lead follow-ups in Slack #leads (2027-01-02, per Shruti).

  "in growth/leads channel, please add a bot stating leads that are pending to
   be followed up for all members of the sales team including shruti, sidhant
   mitika. any lead who is in initial discussion done, proposal sent,
   negotiations etc. but not marked as not converted to be in this."

Which leads: not a booking, status Initial Discussions Done / Proposal Sent /
Negotiations Ongoing (sales_dashboard.INTERESTED) — a lead marked Not
Interested / DND / Did not Enquire (not converted) or converted to a booking
drops out. Grouped by the lead's Sales lead (Shruti / Sidhant / Mitika /
Unassigned).

Pending = the latest follow-up date set in the call log is today or earlier,
or no follow-up date is set at all. A lead with a follow-up later on is not
pending (counted as "scheduled"). A lead whose party date has passed is listed
apart — follow up or mark it not converted.

Posts every day at FOLLOWUP_REPORT_TIME (IST, default 10:00) to
SLACK_FOLLOWUP_CHANNEL (default #leads): one message with each person's
count, @-mentioning them, and each person's list as a reply in its thread.
On demand, in any channel the bot is in: "follow ups", "pending followups",
"follow ups mitika".
"""
import asyncio
import logging
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from config import settings
from database import database

logger = logging.getLogger(__name__)

STATUSES = ("Initial Discussions Done", "Proposal Sent", "Negotiations Ongoing")
SHORT = {"Initial Discussions Done": "Initial discussion", "Proposal Sent": "Proposal sent", "Negotiations Ongoing": "Negotiating"}


def _slack_ids() -> Dict[str, str]:
    """Sales lead name -> Slack user ID (for the @-mention)."""
    out = {}
    for part in re.split(r"[,;\n]", settings.SALES_SLACK_IDS or ""):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip().lower()] = v.strip()
    return out


def _fu_date(v) -> Optional[date]:
    s = str(v or "").strip()[:10]
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


async def pending(today: date) -> Dict[str, Any]:
    """{rep: {"overdue": [...], "today": [...], "none": [...], "past_party": [...], "scheduled": n}}"""
    from routers.sales_dashboard import _rep, REPS, _log
    rows = await database.fetch_all(
        """SELECT l.lead_id, l.parent_name, l.phone, l.status, l.event_date, l.event_sales_lead, l.child_names,
                  COALESCE(l.lead_generated_at, l.created_on) AS gen, p.call_log
           FROM leads l LEFT JOIN lead_sales_playbook p ON p.lead_id = l.lead_id
           WHERE COALESCE(l.is_booking, FALSE) = FALSE AND l.status = ANY(:st)
           ORDER BY l.lead_id""", values={"st": list(STATUSES)})
    out: Dict[str, Any] = {r: {"overdue": [], "today": [], "none": [], "past_party": [], "scheduled": 0} for r in REPS}
    for r in rows:
        d = dict(r)
        rep = _rep(d["event_sales_lead"])
        box = out.setdefault(rep, {"overdue": [], "today": [], "none": [], "past_party": [], "scheduled": 0})
        calls = sorted([c for c in _log(d.pop("call_log")) if c.get("date")],
                       key=lambda c: (c.get("date") or "", c.get("time") or "", c.get("at") or ""))
        fu = next((c.get("followup_at") for c in reversed(calls) if c.get("followup_at")), None)
        d["fu"] = _fu_date(fu)
        d["fu_time"] = str(fu)[11:16] if fu and len(str(fu)) >= 16 else None
        d["last_call"] = _fu_date(calls[-1]["date"]) if calls else None
        d["last_disp"] = calls[-1].get("disposition") if calls else None
        if d["event_date"] and d["event_date"] < today:
            box["past_party"].append(d)
        elif d["fu"] is None:
            box["none"].append(d)
        elif d["fu"] < today:
            box["overdue"].append(d)
        elif d["fu"] == today:
            box["today"].append(d)
        else:
            box["scheduled"] += 1
    for box in out.values():
        box["overdue"].sort(key=lambda d: d["fu"])
        box["today"].sort(key=lambda d: d["fu_time"] or "99")
        box["none"].sort(key=lambda d: (d["last_call"] or date.min))
        box["past_party"].sort(key=lambda d: d["event_date"])
    return out


def _ago(d: Optional[date], today: date) -> str:
    if not d:
        return "never called"
    n = (today - d).days
    return "called today" if n == 0 else ("called yesterday" if n == 1 else f"last call {n} days ago")


def _t12(hm: str) -> str:
    try:
        h, m = map(int, hm.split(":"))
        return f"{h % 12 or 12}{'' if m == 0 else ':%02d' % m} {'AM' if h < 12 else 'PM'}"
    except ValueError:
        return hm


def _line(d, today: date, what: str) -> str:
    link = f"<{settings.SITE_URL.rstrip('/')}/sales-leads.html?lead_id={d['lead_id']}|#{d['lead_id']}>"
    bits = [f"{link} {d['parent_name'] or ''}".strip(), SHORT.get(d["status"], d["status"])]
    if d["phone"]:
        bits.append(d["phone"])
    if d["event_date"]:
        bits.append(f"party {d['event_date']:%d %b}")
    if what == "overdue":
        n = (today - d["fu"]).days
        bits.append(f"follow-up was {d['fu']:%d %b} ({n} day{'s' if n != 1 else ''} late)")
    elif what == "today":
        bits.append("follow-up today" + (f" {_t12(d['fu_time'])}" if d["fu_time"] else ""))
    elif what == "none":
        bits.append(f"no follow-up date · {_ago(d['last_call'], today)}")
    elif what == "past_party":
        bits.append("party date passed — follow up or mark not converted")
    return "• " + " · ".join(bits)


def rep_text(rep: str, box: Dict[str, Any], today: date) -> str:
    lines = [f"*{rep}* — {len(box['overdue']) + len(box['today']) + len(box['none'])} to follow up"]
    for key, title in (("overdue", "🔴 Overdue"), ("today", "🟠 Due today"), ("none", "⚪ No follow-up date set")):
        if box[key]:
            lines.append(f"\n{title} ({len(box[key])})")
            lines += [_line(d, today, key) for d in box[key]]
    if box["past_party"]:
        lines.append(f"\n⚫ Party date passed ({len(box['past_party'])})")
        lines += [_line(d, today, "past_party") for d in box["past_party"]]
    if box["scheduled"]:
        lines.append(f"\n✅ {box['scheduled']} more with a follow-up set for later")
    if len(lines) == 1:
        lines.append("Nothing pending 🎉")
    return "\n".join(lines)


def header_text(data: Dict[str, Any], today: date) -> str:
    ids = _slack_ids()
    lines = [f"📞 *Lead follow-ups — {today:%a, %d %b}*",
             "_Leads at Initial discussion / Proposal sent / Negotiating, not converted yet. Lists in the thread._"]
    for rep, box in data.items():
        n_due = len(box["overdue"]) + len(box["today"]) + len(box["none"])
        if not (n_due or box["past_party"] or box["scheduled"]):
            continue
        who = f"<@{ids[rep.lower()]}>" if rep.lower() in ids else f"*{rep}*"
        parts = [f"{n_due} to follow up" if n_due else "all caught up ✅"]
        if box["overdue"]:
            parts.append(f"{len(box['overdue'])} overdue")
        if box["past_party"]:
            parts.append(f"{len(box['past_party'])} party date passed")
        lines.append(f"• {who}: " + " · ".join(parts))
    if len(lines) == 2:
        lines.append("Nothing pending 🎉")
    return "\n".join(lines)


async def _send_long(channel: str, thread: Optional[str], text: str) -> Dict[str, Any]:
    from routers.slack_leads import slack_api
    first = None
    chunk, size = [], 0
    for line in text.split("\n"):
        if chunk and size + len(line) > 3500:
            r = await slack_api("chat.postMessage", channel=channel, thread_ts=thread, text="\n".join(chunk),
                                unfurl_links=False, unfurl_media=False)
            first = first or r
            chunk, size = [], 0
        chunk.append(line); size += len(line) + 1
    if chunk:
        r = await slack_api("chat.postMessage", channel=channel, thread_ts=thread, text="\n".join(chunk),
                            unfurl_links=False, unfurl_media=False)
        first = first or r
    return first or {}


async def post_report(channel: str, thread: Optional[str] = None, only: Optional[str] = None) -> None:
    from routers.slack_leads import IST
    today = datetime.now(IST).date()
    data = await pending(today)
    if only:
        rep = next((r for r in data if r.lower().startswith(only.lower())), None)
        if not rep:
            await _send_long(channel, thread, f"I don't know a sales lead called {only}. Try: " + ", ".join(data))
            return
        await _send_long(channel, thread, rep_text(rep, data[rep], today))
        return
    head = await _send_long(channel, thread, header_text(data, today))
    parent = thread or head.get("ts")
    for rep, box in data.items():
        if box["overdue"] or box["today"] or box["none"] or box["past_party"]:
            await _send_long(channel, parent, rep_text(rep, box, today))


def parse_request(text: str) -> Optional[str]:
    """"" for everyone, a name for one person, None if not a follow-ups request."""
    t = re.sub(r"<@[A-Z0-9]+>", "", text or "").strip().lower()
    m = re.fullmatch(r"(?:show\s+|list\s+|pending\s+|my\s+)?(?:lead\s+)?follow[\s-]*ups?(?:\s+pending)?(?:\s+(?:for\s+)?([a-z]+))?\s*[?.!]*", t)
    if not m:
        return None
    return (m.group(1) or "") if (m.group(1) or "") not in ("today", "all", "please", "pls", "list") else ""


async def scheduler():
    """Started from main.py: posts once per IST day at FOLLOWUP_REPORT_TIME."""
    from routers.slack_leads import IST
    while True:
        try:
            if settings.SLACK_BOT_TOKEN and settings.SLACK_FOLLOWUP_CHANNEL:
                now = datetime.now(IST)
                hh, mm = (settings.FOLLOWUP_REPORT_TIME or "10:00").split(":")
                due = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
                flag = f"followup_report_{now.date().isoformat()}"
                if now >= due and not await database.fetch_one("SELECT key FROM app_flags WHERE key = :k", values={"k": flag}):
                    await database.execute("INSERT INTO app_flags (key) VALUES (:k) ON CONFLICT DO NOTHING", values={"k": flag})
                    await post_report(settings.SLACK_FOLLOWUP_CHANNEL)
                    logger.info("Follow-ups posted to Slack")
        except Exception as exc:
            logger.warning(f"Follow-ups Slack post failed: {exc}")
        await asyncio.sleep(60)
