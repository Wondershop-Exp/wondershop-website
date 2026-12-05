-- 2026-12-05, per Shruti: host checklist per booking (stations, who, items; host ticks).
CREATE TABLE IF NOT EXISTS host_checklists (
    id          SERIAL PRIMARY KEY,
    lead_id     INTEGER NOT NULL UNIQUE,
    token       TEXT NOT NULL UNIQUE,
    stations    JSONB NOT NULL DEFAULT '[]'::jsonb,
    ticks       JSONB NOT NULL DEFAULT '{}'::jsonb,
    opened_at   TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by  TEXT
);
