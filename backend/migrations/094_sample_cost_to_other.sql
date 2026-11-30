-- 2026-11-30, per Shruti: "Sample" is no longer its own cost category - it goes
-- under Other costs. Move any Sample costs already entered into Other, keeping
-- "Sample" at the start of the description so they can still be found.
-- Safe to run more than once (applied on startup by db_ensure.py).
UPDATE finance_costs
   SET category = 'other',
       description = CASE WHEN COALESCE(description, '') ILIKE 'sample%' THEN description
                          ELSE TRIM('Sample - ' || COALESCE(description, '')) END
 WHERE category = 'sample';
