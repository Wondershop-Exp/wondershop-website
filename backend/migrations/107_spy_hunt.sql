-- 2027-01-01, per Shruti: scavenger / Horcrux hunt after the spy stations —
-- doing it (yes / no / unsure), which kind and way, the list or clues linked
-- from the library (kit_docs kind 'hunt') and edited for the party.
ALTER TABLE spy_clue_jobs ADD COLUMN IF NOT EXISTS hunt JSONB NOT NULL DEFAULT '{}'::jsonb;
