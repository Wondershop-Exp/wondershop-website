-- 098: Decor rating + comments on the decor approvals page (2026-12-06, per Shruti).
-- 1–5 stars and a comment per decor job card. Safe to run again.
ALTER TABLE decor_job_cards ADD COLUMN IF NOT EXISTS rating SMALLINT;
ALTER TABLE decor_job_cards ADD COLUMN IF NOT EXISTS rating_comment TEXT;
ALTER TABLE decor_job_cards ADD COLUMN IF NOT EXISTS rated_by TEXT;
ALTER TABLE decor_job_cards ADD COLUMN IF NOT EXISTS rated_at TIMESTAMPTZ;
