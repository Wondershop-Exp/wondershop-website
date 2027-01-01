"""
Request throttling + hardening headers (added 2026-09-21, security review).

What this does
  * Admin password guessing: after ADMIN_MAX_FAILS wrong X-Admin-Password
    attempts from one IP inside ADMIN_FAIL_WINDOW_S, that IP is locked out
    for ADMIN_LOCK_S (even a correct password is refused during the lock).
  * Public-form abuse: per-IP caps on the endpoints anyone on the internet
    can POST to (lead submit, vendor onboarding, coupon checks, ...).
  * Oversized request bodies are refused before they are read.
  * Adds X-Content-Type-Options / Referrer-Policy (and no-store on admin).

Limits: state is kept in memory, so it is per server process and resets
when Railway restarts the service. That is fine for one instance; if the API
is ever scaled to several instances, move this to Redis.

The client IP is the LAST X-Forwarded-For entry (the one Railway's own proxy
appends), so a caller cannot dodge a limit by sending a fake header.
"""
import hmac
import logging
import re
import time
from collections import defaultdict, deque

from fastapi import Request
from fastapi.responses import JSONResponse

from config import settings

logger = logging.getLogger(__name__)

ADMIN_MAX_FAILS = 10
ADMIN_FAIL_WINDOW_S = 15 * 60
ADMIN_LOCK_S = 15 * 60

MAX_BODY_BYTES = 12 * 1024 * 1024  # partner form: cheque (5MB) + volunteer resume (5MB); JSON bodies are tiny
# The partner form carries files: carnival catalogues (up to 50MB in all) or a
# host's photos, plus the cheque. Only that one (rate-limited) path gets the
# bigger cap (2026-10-14).
PARTNER_FORM_MAX_BYTES = 60 * 1024 * 1024
# Venue form uploads (2026-10-31): one video up to 30 MB per request.
VENUE_MEDIA_MAX_BYTES = 32 * 1024 * 1024
_VENUE_MEDIA_RX = re.compile(r"/api/venue-info/[A-Za-z0-9_-]+/media|/api/admin/venues/\d+/media"
                             # decorator job card videos, up to 30 MB (2026-11-21)
                             r"|/api/decor-job/[A-Za-z0-9_-]+/photo/[a-z0-9-]+|/api/admin/decor-job/\d+/photo/[a-z0-9-]+"
                             r"|/api/admin/packaging/lists/\d+/icards|/api/admin/packaging/lists/\d+/host-docs/file"
                             r"|/api/admin/kit-docs/extract|/api/admin/kit-docs/\d+/file|/api/admin/host-checklist/\d+/floor-plan")   # spy icards, host folder files (2027-01-01)
# Partner catalogue upload in the Partners tab (2026-11-12): PDFs up to 40 MB.
CATALOGUE_MAX_BYTES = 45 * 1024 * 1024
_CATALOGUE_RX = re.compile(r"/api/admin/vendors/\d+/items/import")

# (method, path, path_is_prefix, max_requests, window_seconds)
PUBLIC_LIMITS = [
    ("POST", "/api/vendor-onboarding/submit", False, 20, 3600),
    ("GET", "/api/vendor-onboarding/pincode/", True, 60, 600),
    ("GET", "/api/vendor-onboarding/prefill/", True, 30, 600),
    ("GET", "/api/vendor-onboarding/categories", False, 60, 600),
    ("POST", "/api/leads/submit", False, 40, 3600),
    ("POST", "/api/leads/finalize-notify", False, 40, 3600),
    ("POST", "/api/leads/abandoned-cart", False, 40, 3600),
    ("POST", "/api/leads/validate-coupon", False, 30, 600),
    ("POST", "/api/leads/redeem-service", False, 20, 600),
    ("GET", "/api/config/coupons/validate/", True, 30, 600),
    ("POST", "/api/order/start", False, 30, 3600),
    # AiSensy calls this once per WhatsApp event, all from its own servers —
    # generous, just a ceiling against a runaway sender (2026-10-12).
    ("POST", "/api/integrations/aisensy/webhook", False, 5000, 3600),
    ("POST", "/api/integrations/slack/events", False, 2000, 3600),
    # Venue form (2026-10-31): saves + uploads from the customer's phone.
    ("POST", "/api/venue-info/", True, 300, 3600),
    # Training guides' AI voice (2026-11-12): public, so keep it tight.
    ("POST", "/api/training/tts", False, 40, 3600),
    # Team training portal (2026-12-24): code login + guide fetch. Wrong codes
    # are also counted per IP inside routers/training_portal.py.
    ("POST", "/api/training/login", False, 30, 900),
    ("GET", "/api/training/module/", True, 300, 3600),
    # Decorator job card link (2026-11-16): completion photos from the decorator's phone.
    ("POST", "/api/decor-job/", True, 120, 3600),
    # Spy clue prep link (2026-11-19): Shilpa ticks each envelope as she fills it.
    ("POST", "/api/spy-clue-job/", True, 600, 3600),
    ("GET", "/api/spy-clue-job/", True, 300, 3600),
    # Shilpa's PIN home in the team app (2026-12-21) — tight, it's a PIN.
    ("POST", "/api/ops-hub", True, 40, 900),
    # Host checklist link (2026-12-05): the host ticks every station item.
    ("POST", "/api/host-checklist/", True, 600, 3600),
    ("GET", "/api/host-checklist/", True, 300, 3600),
]

# ─── Roles (2026-10-01, per Shruti: "separate out logins for the sales team.
# sales team should be able to see: sales lead module, leads module,
# bookings module, calendar") ────────────────────────────────────────────
# The X-Admin-Password header now carries one of two passwords:
#   ADMIN_PASSWORD -> "admin": everything, as before.
#   SALES_PASSWORD -> "sales": ONLY the calls listed in SALES_ALLOWED below.
# Enforced here, in the one middleware every request passes through, so no
# individual endpoint can forget to check — a new admin endpoint is closed to
# the sales login until it is deliberately added to this list.
def password_role(pw):
    """'admin', 'sales' or None for the given X-Admin-Password value."""
    if not pw:
        return None
    b = pw.encode("utf-8")
    if settings.ADMIN_PASSWORD and hmac.compare_digest(b, settings.ADMIN_PASSWORD.encode("utf-8")):
        return "admin"
    if settings.SALES_PASSWORD and hmac.compare_digest(b, settings.SALES_PASSWORD.encode("utf-8")):
        return "sales"
    return None


_ID = r"[0-9]+"
SALES_ALLOWED = [(m, re.compile(p)) for m, p in [
    ("GET",  r"/api/admin/whoami"),
    ("GET",  r"/api/admin/status-options"),
    # Leads, Bookings and Calendar tabs all read this one list endpoint.
    ("GET",  r"/api/admin/bookings"),
    ("GET",  rf"/api/admin/bookings/{_ID}"),
    ("POST", rf"/api/admin/bookings/{_ID}/(field|status|convert|cancel|invoice/send|summary/send|tbc|line-quotes|lead-source|sales-lead|custom-activity|team-reminder)"),
    # Quotation PDF of a booking (2026-10-06).
    ("GET",  rf"/api/admin/bookings/{_ID}/quotation\.pdf"),
    # Feedback link on the booking page (2027-01-01, per Shruti)
    ("*",    rf"/api/admin/feedback/{_ID}(/email|/whatsapp)?"),
    ("GET",  rf"/api/admin/bookings/{_ID}/invoice\.pdf"),   # invoice preview (2026-11-02)
    # Decor reference images on a lead/booking (2026-10-06).
    ("*",    r"/api/admin/decor-refs(/.*)?"),
    # 2026-10-28, per Shruti: "partners should not be visible to sales team" —
    # no partner endpoint at all for sales (the names list used to be allowed
    # for "assigned partner" suggestions; partners are now assigned only in
    # the admin-only Partners & Expenses section).
    # Sales Leads module (sales-leads.html + its print page).
    ("*",    r"/api/admin/sales-leads(/.*)?"),
    # Sales Dashboard (2026-10-16) - read only; spend stays admin-only (the
    # /spend endpoints are not listed, and the API strips spend for sales).
    ("GET",  r"/api/admin/sales-dashboard"),
    ("GET",  r"/api/admin/sales-performance"),
    ("GET",  r"/api/admin/hub/sales"),   # team app sales home (2026-12-21)   # sales landing page (2026-10-20)
    # Spy-party registration panel inside a booking.
    ("*",    rf"/api/spy-registration/admin/{_ID}(/.*)?"),
    # Final e-invite on a booking (2026-10-14). The "show on website" switch
    # is checked for admin inside routers/booking_invites.py.
    ("*",    rf"/api/admin/bookings/{_ID}/invite(/.*)?"),
    # Venue & society form on a booking (2026-10-31).
    ("*",    rf"/api/admin/bookings/{_ID}/venue-info(/.*)?"),
    # Ops sheet of a booking (2026-11-13).
    ("GET",  rf"/api/admin/bookings/{_ID}/ops-sheet"),
    # Venue master (2026-11-13) — delete is checked for admin inside routers/venues.py.
    ("*",    r"/api/admin/venues(/.*)?"),
    ("GET",  rf"/api/admin/lead-venues/{_ID}"),
]]


def sales_may(method: str, path: str) -> bool:
    return any((m == "*" or m == method) and rx.fullmatch(path) for m, rx in SALES_ALLOWED)


_fails = defaultdict(deque)   # ip -> times of wrong admin passwords
_locked_until = {}            # ip -> epoch seconds
_hits = defaultdict(deque)    # (rule index, ip) -> request times
_calls = 0


def client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[-1].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def _prune(dq: deque, now: float, window: float) -> None:
    while dq and now - dq[0] > window:
        dq.popleft()


def _sweep(now: float) -> None:
    """Drop stale keys now and then so the dicts cannot grow without bound."""
    for ip in [k for k, v in _locked_until.items() if v <= now]:
        _locked_until.pop(ip, None)
    for k in [k for k, dq in _fails.items() if not dq or now - dq[-1] > ADMIN_FAIL_WINDOW_S]:
        _fails.pop(k, None)
    for k in [k for k, dq in _hits.items() if not dq or now - dq[-1] > 3600]:
        _hits.pop(k, None)


async def security_middleware(request: Request, call_next):
    global _calls
    if request.method == "OPTIONS":            # CORS preflight — never throttle
        return await call_next(request)

    now = time.time()
    path = request.url.path
    ip = client_ip(request)

    _calls += 1
    if _calls % 500 == 0:
        _sweep(now)

    cl = request.headers.get("content-length", "")
    _cap = (PARTNER_FORM_MAX_BYTES if path == "/api/vendor-onboarding/submit"
            else VENUE_MEDIA_MAX_BYTES if _VENUE_MEDIA_RX.fullmatch(path)
            else CATALOGUE_MAX_BYTES if _CATALOGUE_RX.fullmatch(path) else MAX_BODY_BYTES)
    if cl.isdigit() and int(cl) > _cap:
        return JSONResponse({"detail": "That upload is too large."}, status_code=413)

    for i, (method, rule_path, is_prefix, max_req, window) in enumerate(PUBLIC_LIMITS):
        if request.method == method and (path.startswith(rule_path) if is_prefix else path == rule_path):
            dq = _hits[(i, ip)]
            _prune(dq, now, window)
            if len(dq) >= max_req:
                retry = int(window - (now - dq[0])) + 1
                logger.warning("Rate limit hit: %s %s from %s", method, path, ip)
                return JSONResponse(
                    {"detail": "Too many requests. Please try again in a few minutes."},
                    status_code=429, headers={"Retry-After": str(retry)},
                )
            dq.append(now)
            break

    has_pw = "x-admin-password" in request.headers
    if has_pw:
        until = _locked_until.get(ip, 0)
        if until > now:
            return JSONResponse(
                {"detail": f"Too many incorrect password attempts. Try again in {int((until - now) // 60) + 1} minute(s)."},
                status_code=429, headers={"Retry-After": str(int(until - now) + 1)},
            )

    if has_pw and password_role(request.headers.get("x-admin-password")) == "sales" \
            and not sales_may(request.method, path):
        logger.warning("Sales login blocked: %s %s from %s", request.method, path, ip)
        return JSONResponse({"detail": "The sales login doesn't have access to this."}, status_code=403)

    response = await call_next(request)

    if has_pw:
        if response.status_code == 401:
            dq = _fails[ip]
            _prune(dq, now, ADMIN_FAIL_WINDOW_S)
            dq.append(now)
            if len(dq) >= ADMIN_MAX_FAILS:
                _locked_until[ip] = now + ADMIN_LOCK_S
                dq.clear()
                logger.warning("Admin login locked for %s after %d wrong passwords", ip, ADMIN_MAX_FAILS)
        elif response.status_code < 400:
            _fails.pop(ip, None)

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if path.startswith("/api/admin"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response
