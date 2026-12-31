-- 2027-01-01, per Shruti: icards on a spy party's packing list, so the
-- packing team can check them. One file per list (preview image or PDF).
CREATE TABLE IF NOT EXISTS packaging_files (
    id          SERIAL PRIMARY KEY,
    list_id     INTEGER NOT NULL REFERENCES packaging_lists(id) ON DELETE CASCADE,
    kind        VARCHAR(20) NOT NULL DEFAULT 'icards',
    filename    VARCHAR(200),
    mime        VARCHAR(80),
    data        BYTEA NOT NULL,
    uploaded_by VARCHAR(80),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (list_id, kind)
);
