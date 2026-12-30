-- 2026-12-30, per Shruti: Birth Date on the sales panel = leads.child_dobs
-- (the booking's "Child DOB(s)"). One-time backfill for earlier leads:
--   1. a DOB edited on the booking (override) is copied onto the lead;
--   2. otherwise, no DOB → the event date.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM app_flags WHERE key = 'backfill_child_dobs_103') THEN
    UPDATE leads l SET child_dobs = o.customer_choice_override
      FROM booking_field_overrides o
     WHERE o.lead_id = l.lead_id AND o.field_key = 'child_dobs'
       AND COALESCE(TRIM(o.customer_choice_override), '') <> '';
    UPDATE leads SET child_dobs = to_char(event_date, 'YYYY-MM-DD')
     WHERE COALESCE(TRIM(child_dobs), '') = '' AND event_date IS NOT NULL;
    INSERT INTO app_flags (key) VALUES ('backfill_child_dobs_103');
  END IF;
END $$;
