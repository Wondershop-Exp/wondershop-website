-- 2027-01-01, per Shruti: a library document can be a file as it is (e.g. the
-- Harry Potter Horcrux picture sheet the kids look at), printed from the
-- packing list's Host folder.
ALTER TABLE kit_docs ADD COLUMN IF NOT EXISTS file_data BYTEA;
ALTER TABLE kit_docs ADD COLUMN IF NOT EXISTS file_mime VARCHAR(80);
ALTER TABLE kit_docs ADD COLUMN IF NOT EXISTS file_name VARCHAR(200);
