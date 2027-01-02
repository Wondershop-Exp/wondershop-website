import logging
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager

from config import settings
from security import security_middleware
import re
import sheet_sync
from database import connect_db, disconnect_db
from routers import catalogue, cart, leads, config, admin, instagram, packaging, vendors, dashboard, sales_leads, vendor_onboarding, spy_registration, decor_refs, feedback, event_team, aisensy_webhook, slack_leads, booking_invites, finance, sales_dashboard, sorting_hat, daily_report

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("=== Wondershop API starting ===")
    logger.info(f"WhatsApp Phone Number ID : {settings.WHATSAPP_PHONE_NUMBER_ID}")
    logger.info(f"WhatsApp API URL         : {settings.WHATSAPP_API_URL}")
    logger.info(f"WS_PHONE_1               : {settings.WS_PHONE_1}")
    logger.info(f"WS_PHONE_2               : {settings.WS_PHONE_2}")
    logger.info(f"Gmail API configured     : {bool(settings.GMAIL_CLIENT_ID)}")
    await connect_db()
    from db_ensure import ensure_schema
    await ensure_schema()   # idempotent column/table top-ups (2026-10-06)
    import asyncio
    _report_task = asyncio.create_task(daily_report.scheduler())   # daily Slack update (2026-10-20)
    from routers import party_reminder as _pr
    _pr_task = asyncio.create_task(_pr.scheduler())   # day-before team email (2026-11-29)
    from routers import decor_checks as _dc
    _dc_task = asyncio.create_task(_dc.scheduler())   # daily decor components check (2026-12-05)
    from routers import booking_calendar as _bc
    _bc_task = asyncio.create_task(_bc.scheduler())   # bookings on contact@ calendar (2026-12-07)
    from routers import followups as _fu
    _fu_task = asyncio.create_task(_fu.scheduler())   # daily pending lead follow-ups in #leads (2027-01-02)
    yield
    _report_task.cancel()
    _pr_task.cancel()
    _dc_task.cancel()
    _bc_task.cancel()
    _fu_task.cancel()
    await disconnect_db()

app = FastAPI(
    title="Wondershop Experiences API",
    description="Build a Birthday platform — source of truth: WS_DataDictionary_v1.docx",
    version="2.0.0",
    lifespan=lifespan,
    docs_url="/docs" if settings.ENABLE_API_DOCS else None,
    redoc_url="/redoc" if settings.ENABLE_API_DOCS else None,
    openapi_url="/openapi.json" if settings.ENABLE_API_DOCS else None,
)

# 2026-10-05, per Shruti — "1 row per lead/booking ... from any panel": after
# any successful change to a lead (admin Leads/Bookings or the Sales
# Quotation Module), refresh that lead's row in the Google Sheet. Done here,
# once, so no endpoint can forget it — including ones added later. Runs in
# the background (debounced), never slows down or fails the request.
_SHEET_SYNC_PATH = re.compile(r"^/api/admin/(?:bookings|sales-leads)/(\d+)(?:/|$)")


async def sheet_sync_middleware(request, call_next):
    response = await call_next(request)
    if request.method in ("POST", "PATCH", "PUT", "DELETE") and response.status_code < 400:
        m = _SHEET_SYNC_PATH.match(request.url.path)
        if m:
            sheet_sync.schedule_sync(int(m.group(1)))
    return response


app.middleware("http")(sheet_sync_middleware)

# Added BEFORE the CORS middleware on purpose: the last middleware added is the
# outermost one, and CORS must wrap everything so that our 429/413 replies still
# carry CORS headers (otherwise the browser hides the message from the page).
app.middleware("http")(security_middleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routers
app.include_router(catalogue.router, prefix="/api/catalogue", tags=["Catalogue"])
app.include_router(cart.router,      prefix="/api",           tags=["Orders & Cart"])
app.include_router(leads.router,     prefix="/api/leads",     tags=["Leads"])
app.include_router(config.router,    prefix="/api/config",    tags=["Config"])
app.include_router(admin.router,     prefix="/api/admin",     tags=["Admin"])
app.include_router(instagram.router, prefix="/api/instagram", tags=["Instagram"])
app.include_router(packaging.router,  prefix="/api",           tags=["Packaging"])
app.include_router(vendors.router,    prefix="/api/admin",     tags=["Vendors"])
app.include_router(dashboard.router,  prefix="/api/admin",     tags=["Dashboard"])
app.include_router(daily_report.router, prefix="/api/admin", tags=["Daily Report"])
from routers import party_reminder as _party_reminder
app.include_router(_party_reminder.router, prefix="/api", tags=["Party reminder"])
from routers import decor_checks as _decor_checks
app.include_router(_decor_checks.router, prefix="/api", tags=["Decor checks"])
from routers import hub as _hub
app.include_router(_hub.router, prefix="/api", tags=["Team app"])
from routers import host_app as _host_app
app.include_router(_host_app.router, prefix="/api", tags=["Host app"])   # 2027-01-01 host app (training code)
from routers import theme_content as _theme_content
app.include_router(_theme_content.router, prefix="/api", tags=["Host app"])   # 2027-01-01 host content per theme / party
from routers import kit_docs as _kit_docs
app.include_router(_kit_docs.router, prefix="/api", tags=["Host folder"])   # 2027-01-01 host folder docs + print pages
from routers import party_page as _party_page
app.include_router(_party_page.router, prefix="/api", tags=["Party page"])
from routers import host_checklists as _host_checklists
app.include_router(_host_checklists.router, prefix="/api", tags=["Host checklist"])
app.include_router(finance.router,    prefix="/api/admin",     tags=["Finance"])  # 2026-10-14 finance dashboard (admin only)
app.include_router(sales_dashboard.router, prefix="/api/admin", tags=["Sales Dashboard"])  # 2026-10-16 funnel / daily summary (spend admin-only)
app.include_router(sales_leads.router, prefix="/api",           tags=["Sales Leads"])
app.include_router(vendor_onboarding.router, prefix="/api/vendor-onboarding", tags=["Vendor Onboarding"])
app.include_router(spy_registration.router, prefix="/api/spy-registration", tags=["Spy Agent Registration"])
app.include_router(decor_refs.router, prefix="/api", tags=["Decor Reference Images"])
app.include_router(feedback.router, prefix="/api", tags=["Event Feedback"])
app.include_router(event_team.router, prefix="/api", tags=["Event Team"])
# 2026-10-12 — Instagram ad leads from AiSensy (webhook) -> Leads.
app.include_router(aisensy_webhook.router, prefix="/api", tags=["AiSensy Leads"])
# 2026-10-20 — leads posted in Slack (#insta-leads) by the sales team -> Leads.
app.include_router(slack_leads.router, prefix="/api", tags=["Slack Leads"])
# 2026-10-14 — final e-invite on a booking (+ "show on the website").
app.include_router(booking_invites.router, prefix="/api", tags=["Booking Invites"])
app.include_router(sorting_hat.router, prefix="/api", tags=["Sorting Hat"])  # 2026-10-18 volunteer passcode app
import booking_quote
app.include_router(booking_quote.router, prefix="/api", tags=["Booking Quotation"])
from routers import venue_info
import ops_sheet
app.include_router(ops_sheet.router, prefix="/api", tags=["Ops Sheet"])   # 2026-11-13 booking ops sheet
app.include_router(venue_info.router, prefix="/api", tags=["Venue Info"])   # 2026-10-31 venue & society form
from routers import venues
app.include_router(venues.router, prefix="/api/admin", tags=["Venues"])   # 2026-11-13 venue master
from routers import decor_jobs
app.include_router(decor_jobs.router, prefix="/api", tags=["Decorator Job Card"])   # 2026-11-16 decorator job card
from routers import spy_clues
app.include_router(spy_clues.router, prefix="/api", tags=["Spy Clue Prep"])   # 2026-11-19 spy clue matrices + Shilpa's envelope link (admin only)
from routers import training_portal
app.include_router(training_portal.router, prefix="/api", tags=["Training portal"])   # 2026-12-24 code-protected team training
from routers import training_tts
app.include_router(training_tts.router, prefix="/api", tags=["Training"])   # 2026-11-12 AI voice for training guides

@app.get("/")
async def root():
    return {"status": "ok", "message": "Wondershop API is running"}

@app.get("/health")
async def health():
    return {"status": "healthy"}
