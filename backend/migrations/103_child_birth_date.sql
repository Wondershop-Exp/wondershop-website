-- 2026-12-30, per Shruti: child's birth date on the sales panel.
ALTER TABLE leads ADD COLUMN IF NOT EXISTS child_birth_date DATE;
