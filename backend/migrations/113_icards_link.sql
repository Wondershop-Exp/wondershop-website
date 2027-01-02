-- 2027-01-02, per Shruti: icards are linked from Google Drive (made by the
-- spy-party-icards agent), not uploaded into the packing list.
ALTER TABLE packaging_lists ADD COLUMN IF NOT EXISTS icards_url VARCHAR(500);
