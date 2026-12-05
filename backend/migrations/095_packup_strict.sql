-- 2026-12-05, per Shruti: "add a checkbox in packup time section asking if
-- the packup time is strict" (restaurants). 'Yes' or NULL.
ALTER TABLE lead_sales_playbook ADD COLUMN IF NOT EXISTS packup_strict TEXT;
