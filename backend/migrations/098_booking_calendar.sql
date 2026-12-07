-- 2026-12-07, per Shruti: every booking on contact@'s Google Calendar.
CREATE TABLE IF NOT EXISTS booking_calendar (
    lead_id    INTEGER PRIMARY KEY,
    event_id   TEXT NOT NULL,
    sig        TEXT,
    synced_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
