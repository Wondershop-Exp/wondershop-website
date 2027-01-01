-- 2027-01-01, per Shruti: documents the host is given (script, quiz, Guess
-- in 10, team score sheet…). kit_docs = the standard library (digitized,
-- editable); packaging_host_docs = the copies in one party's packing list
-- "Host folder", editable for that event.
CREATE TABLE IF NOT EXISTS kit_docs (
    id          SERIAL PRIMARY KEY,
    title       VARCHAR(120) NOT NULL,
    kind        VARCHAR(20) NOT NULL DEFAULT 'other',   -- script | quiz | guess | score | other
    theme_key   VARCHAR(40),
    body        TEXT NOT NULL DEFAULT '',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by  VARCHAR(80)
);
CREATE TABLE IF NOT EXISTS packaging_host_docs (
    id          SERIAL PRIMARY KEY,
    list_id     INTEGER NOT NULL REFERENCES packaging_lists(id) ON DELETE CASCADE,
    doc_id      INTEGER,
    title       VARCHAR(120) NOT NULL,
    kind        VARCHAR(20) NOT NULL DEFAULT 'other',
    body        TEXT NOT NULL DEFAULT '',
    sort_order  INTEGER NOT NULL DEFAULT 0,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by  VARCHAR(80)
);
-- a printed file instead of text (welcome poster, a PDF as is)
ALTER TABLE packaging_host_docs ADD COLUMN IF NOT EXISTS file_data BYTEA;
ALTER TABLE packaging_host_docs ADD COLUMN IF NOT EXISTS file_mime VARCHAR(80);
ALTER TABLE packaging_host_docs ADD COLUMN IF NOT EXISTS file_name VARCHAR(200);
CREATE INDEX IF NOT EXISTS idx_phd_list ON packaging_host_docs (list_id);
INSERT INTO kit_docs (title, kind, body)
SELECT 'Team score sheet', 'score', E'Teams:\nTEAM RED | \nTEAM YELLOW | \nTEAM BLUE | \nTEAM GREEN | \n\nCategories:\nSpy treasure hunt\nScavenger hunt / Horcrux hunt\nGuess in 10\nWarm-up games\nAdditional task 1\nAdditional task 2\nAdditional task 3\nAdditional task 4'
WHERE NOT EXISTS (SELECT 1 FROM kit_docs WHERE kind = 'score');
