-- 2027-01-01, per Shruti: a floor plan picture uploaded on the host checklist
-- (the Furniture section also shows the venue portal's floor plans).
ALTER TABLE host_checklists ADD COLUMN IF NOT EXISTS fp_data BYTEA;
ALTER TABLE host_checklists ADD COLUMN IF NOT EXISTS fp_mime VARCHAR(80);
