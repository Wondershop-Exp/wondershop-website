-- 102: Team training portal (2026-12-24, per Shruti — "an internal page,
-- password protected (6 digit code), which will be shared with the
-- volunteers who are doing the harry potter event. we can revoke the access
-- from the volunteers at any point of time ... each section will be access
-- controlled").
--   training_codes    one 6-digit code per person: role (staff / host /
--                     volunteer), which modules it opens, optional expiry,
--                     revoke at any time.
--   training_modules  the guide content (JSON), kept in the database and NOT
--                     in the website code — every file in the repo is
--                     publicly reachable on the website. Imported from the
--                     admin page (training-access.html).
-- Safe to run again.
CREATE TABLE IF NOT EXISTS training_codes (
    id           SERIAL PRIMARY KEY,
    code         TEXT NOT NULL UNIQUE,
    person_name  TEXT NOT NULL,
    phone        TEXT,
    role         TEXT NOT NULL DEFAULT 'volunteer',   -- staff | host | volunteer
    modules      JSONB NOT NULL DEFAULT '[]'::jsonb,  -- module keys, or ["*"] for all
    note         TEXT,
    expires_on   DATE,
    revoked_at   TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by   TEXT,
    last_used_at TIMESTAMPTZ,
    uses         INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS training_modules (
    key         TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    content     JSONB NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by  TEXT
);
