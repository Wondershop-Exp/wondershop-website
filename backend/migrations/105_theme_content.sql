-- 2027-01-01, per Shruti: host app content per theme (Harry Potter, Spy,
-- Cricket, Under the sea…): storyline, quiz, script, games (Guess in 10…),
-- plus per-party additions and a host brief, edited from the ops sheet.
CREATE TABLE IF NOT EXISTS theme_content (
    key         VARCHAR(40) PRIMARY KEY,
    title       VARCHAR(80) NOT NULL,
    match_words VARCHAR(200) NOT NULL DEFAULT '',
    content     JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by  VARCHAR(80)
);
CREATE TABLE IF NOT EXISTS party_host_content (
    lead_id     INTEGER PRIMARY KEY,
    theme_key   VARCHAR(40),
    content     JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by  VARCHAR(80)
);
INSERT INTO theme_content (key, title, match_words) VALUES
  ('harry-potter', 'Harry Potter', 'harry, potter, hogwarts, wizard'),
  ('spy', 'Spy', 'spy, detective, secret agent'),
  ('cricket', 'Cricket', 'cricket, ipl'),
  ('under-the-sea', 'Under the sea', 'under the sea, mermaid, ocean, sea')
ON CONFLICT (key) DO NOTHING;
