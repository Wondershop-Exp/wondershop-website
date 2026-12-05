-- 2026-12-05, per Shruti: AI decor checks on the decor job card
-- (components vs decor picture/quote; decorator photo vs mockup).
ALTER TABLE decor_job_cards ADD COLUMN IF NOT EXISTS comp_check JSONB;
ALTER TABLE decor_job_cards ADD COLUMN IF NOT EXISTS comp_checked_at TIMESTAMPTZ;
ALTER TABLE decor_job_cards ADD COLUMN IF NOT EXISTS photo_check JSONB;
ALTER TABLE decor_job_cards ADD COLUMN IF NOT EXISTS photo_checked_at TIMESTAMPTZ;
