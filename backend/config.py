from pydantic_settings import BaseSettings
from typing import List

class Settings(BaseSettings):
    DATABASE_URL: str
    APP_ENV: str = "development"
    SECRET_KEY: str = "dev-secret-change-in-prod"
    ALLOWED_ORIGINS: str = "http://localhost:3000"
    # Interactive API docs (/docs, /redoc, /openapi.json) list every endpoint, so
    # they are OFF by default. Set ENABLE_API_DOCS=true locally if you need them.
    ENABLE_API_DOCS: bool = False

    GMAIL_CLIENT_ID: str = ""
    GMAIL_CLIENT_SECRET: str = ""
    GMAIL_REFRESH_TOKEN: str = ""
    EMAIL_FROM: str = "contact@wondershopexperiences.com"
    EMAIL_TEAM: str = "contact@wondershopexperiences.com"

    WHATSAPP_API_URL: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_ACCESS_TOKEN: str = ""

    # AiSensy (WhatsApp BSP) — replaces direct Meta Cloud API calls above.
    # API key: AiSensy dashboard → Manage → API Key.
    # AISENSY_CAMPAIGN_NAME: the "API Campaign" linked to the CUSTOMER-facing
    # "Booking Confirmed" template (2026-08-14, per Shruti — confirmed via
    # the actual approved template screenshot). Sent to the customer's own
    # WhatsApp number right when their booking is confirmed.
    AISENSY_API_KEY: str = ""
    AISENSY_CAMPAIGN_NAME: str = ""

    # AISENSY_TEAM_CAMPAIGN_NAME: a SEPARATE "API Campaign" + template for
    # internal team alerts (name/phone/theme/city/budget), still to be
    # created in AiSensy — leave unset until that template is approved and
    # its campaign name is added here; team WhatsApp alerts stay a no-op
    # (team still gets the full email) until then.
    AISENSY_TEAM_CAMPAIGN_NAME: str = ""

    # Instagram ad leads from AiSensy (2026-10-12) — routers/aisensy_webhook.py.
    # AISENSY_WEBHOOK_TOKEN: a long random secret you make up; it goes at the
    # end of the webhook URL pasted into AiSensy
    # (.../api/integrations/aisensy/webhook?token=<this>). Blank = the
    # webhook is switched off and refuses every call.
    AISENSY_WEBHOOK_TOKEN: str = ""
    # What every AiSensy webhook lead is tagged with (shown in the Lead
    # Source / Lead Source Platform columns, and the "Instagram" filter).
    AISENSY_LEAD_SOURCE: str = "Instagram"   # approved Lead Source value (2026-10-17)
    AISENSY_LEAD_PLATFORM: str = "AISensy"
    # true = only messages that came from a click on an ad (AiSensy passes
    # the ad's details along) become leads; false (default) = every NEW
    # WhatsApp contact does, with "Ad shown" filled in whenever AiSensy
    # sends it. Known partner (vendor) numbers are always skipped.
    AISENSY_REQUIRE_AD: bool = False

    # Slack lead bot (2026-10-20) — routers/slack_leads.py. Sid posts the new
    # AiSensy / Instagram leads (his usual list, or chat screenshots) in a
    # Slack channel and the bot adds them to Leads. From the Slack app's
    # settings: Basic Information -> Signing Secret, and OAuth & Permissions
    # -> Bot User OAuth Token (xoxb-...). SLACK_LEADS_CHANNEL: the channel ID
    # (C0...) to listen to; blank = any channel the bot has been added to.
    SLACK_SIGNING_SECRET: str = ""
    SLACK_BOT_TOKEN: str = ""
    SLACK_LEADS_CHANNEL: str = ""
    # Vendor contacts channel (2026-10-28, routers/slack_vendors.py): visiting
    # cards / contact notes posted here are saved to the vendor master.
    # Default: the private #vendor-contacts channel. Blank = off.
    SLACK_VENDOR_CHANNEL: str = "C0CCKURLL0K"
    # Packing bot (2026-11-16, routers/slack_packing.py): "ishani f8 ghatkopar"
    # + items posted here are added to that booking's packing list. Channel
    # ID (C0...). Default: the private #packing channel. Blank = off.
    SLACK_PACKING_CHANNEL: str = "C0CHVURV3TP"
    # Meeting bot (2026-11-29, routers/slack_meetings.py): "meeting 1388 tomorrow
    # 4pm with sid" in #leads -> a Google Calendar invite. Team names -> email,
    # and Slack user -> email (who posted it is invited when no one else is named).
    TEAM_EMAILS: str = ("sid=sharma.sidhant10@gmail.com, sidhant=sharma.sidhant10@gmail.com, "
                        "shruti=contact@wondershopexperiences.com, mitika=mitikasangoi@gmail.com")
    TEAM_SLACK_EMAILS: str = ("U0CAGK7LUCW=contact@wondershopexperiences.com, U0CAJCM0482=sharma.sidhant10@gmail.com, "
                              "U0CBPNFELEL=mitikasangoi@gmail.com")
    # Daily business update (routers/daily_report.py, 2026-10-20): channel ID to post
    # to (name or ID), and the IST time (HH:MM) to post at. Blank channel = off.
    SLACK_REPORT_CHANNEL: str = "#business-performance"
    # Pending lead follow-ups (2027-01-02, routers/followups.py): posted daily at
    # FOLLOWUP_REPORT_TIME (IST) to this channel (#leads), each sales lead
    # @-mentioned. Blank channel = off.
    SLACK_FOLLOWUP_CHANNEL: str = "C0CADAM9BL5"
    FOLLOWUP_REPORT_TIME: str = "10:00"
    SALES_SLACK_IDS: str = "Shruti=U0CAGK7LUCW, Sidhant=U0CAJCM0482, Mitika=U0CBPNFELEL"
    DAILY_REPORT_TIME: str = "21:00"
    # Claude API key (console.anthropic.com) — only for reading screenshots
    # posted to the Slack lead bot; text lists work without it.
    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_MODEL: str = "claude-sonnet-5-5"
    # Public site, for the lead links in the bot's Slack replies.
    SITE_URL: str = "https://www.wondershopexperiences.com"

    # Google review link for the post-event feedback page (2026-10-12) —
    # Google Business Profile -> "Ask for reviews" -> copy the link
    # (g.page/r/.../review). Blank = the page hides the Google review step.
    GOOGLE_REVIEW_URL: str = ""

    # Google Sheets — Apps Script webhook URL (no service account needed)
    GOOGLE_SHEET_WEBHOOK_URL: str = ""

    # Spy Agent Registration - a DEDICATED Google Sheet (2026-09-22, per
    # Shruti: keep this off the main Leads & Bookings sheet). One workbook,
    # one worksheet tab created per Spy party (see spy_sheet_webhook.js's
    # setup instructions for creating this sheet + its own Apps Script
    # deployment). Blank = spy_registration.py returns a friendly 503
    # instead of silently dropping submissions.
    SPY_SHEET_WEBHOOK_URL: str = ""

    # WhatsApp Business API (Meta Cloud)
    # Messages go to both WS_PHONE_1 and WS_PHONE_2
    WS_PHONE_1: str = "+919004435362"   # Shruti
    WS_PHONE_2: str = "+919742240477"   # Sidhant

    # UPI for order confirmation QR code
    UPI_ID: str = ""                    # e.g. wondershop@ybl

    # Shared password gate for the internal admin booking-management page
    # (admin.html). Set this in Railway's env vars — never commit a real
    # value here. Leave blank locally and admin.py will reject all requests.
    ADMIN_PASSWORD: str = ""
    # 2026-10-01, per Shruti — "separate out logins for the sales team".
    # A second shared password for the sales team. It opens only Sales
    # Leads, Leads, Bookings and Calendar — security.py's SALES_ALLOWED is
    # the single list of API calls it may make; everything else (Partners
    # with bank details, Dashboard, Packing lists, email check) answers 403.
    # Leave blank to disable sales logins entirely.
    SALES_PASSWORD: str = ""

    # Instagram feed (2026-08-18, per Shruti — "let's fix instagram with
    # meta's free api now"). IG_ACCESS_TOKEN is only the SEED long-lived
    # token — after the first successful call, routers/instagram.py
    # refreshes it automatically and persists the refreshed token in the
    # instagram_cache DB table, so this env var never needs to be updated by
    # hand again (it's only the initial bootstrap value). Calls go through
    # graph.instagram.com/me/media, which resolves to whichever account the
    # token belongs to — IG_USER_ID isn't required for that, it's kept here
    # only for reference/future use. Never commit real values here.
    IG_USER_ID: str = ""
    IG_ACCESS_TOKEN: str = ""

    # GST readiness — Wondershop is not GST-registered yet (2026-09, per
    # Shruti — "will register in sometime"). Keep GST_ENABLED False until
    # registration is complete; invoice_builder.py already reads these three
    # settings and will start showing GSTIN + a CGST/SGST breakdown the
    # moment GST_ENABLED flips to True, with no other code changes needed.
    GST_ENABLED: bool = False
    GSTIN: str = ""
    GST_RATE_PCT: float = 0.0

    # Admin dashboard (2026-09-11, per Shruti/CGO review — "do we have
    # enough system in place to track website performance"). Weekly target
    # is derived as MONTHLY_REVENUE_TARGET / 4.345 (average weeks/month) —
    # update this single number as the growth target changes, rather than
    # a stored weekly figure that drifts out of sync with the monthly one.
    # CGO's PRD target: Rs.1 crore ARR in 9-12 months (~Rs.8-9L/month) —
    # defaulting to the low end.
    MONTHLY_REVENUE_TARGET: float = 800000

    # GA4 Data API — read-only traffic + builder-funnel numbers on the
    # dashboard. Both blank = GA4 cards show a "not connected yet" state
    # instead of erroring. GA4_SERVICE_ACCOUNT_JSON is the FULL JSON key
    # file content for a service account with Viewer access on the GA4
    # property, pasted as one env var (Railway has no file uploads) — never
    # commit a real value here. See backend/GA4_SETUP.md for the one-time
    # setup steps.
    # Traffic / funnel numbers from GA4 are ignored before this date
    # (YYYY-MM-DD; blank = use everything GA4 has). 2026-09-21, per Shruti:
    # visits recorded while the site was still being tested (before it went
    # live on www.wondershopexperiences.com) must not show on the dashboard.
    # GA4 itself can't be purged from our side, so the dashboard just
    # starts counting here. Override with the ANALYTICS_START_DATE env var.
    ANALYTICS_START_DATE: str = "2026-09-21"
    GA4_PROPERTY_ID: str = ""
    GA4_SERVICE_ACCOUNT_JSON: str = ""

    @property
    def origins(self) -> List[str]:
        return [o.strip() for o in self.ALLOWED_ORIGINS.split(",")]

    class Config:
        env_file = ".env"

settings = Settings()
