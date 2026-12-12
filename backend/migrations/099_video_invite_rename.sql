-- 2026-12-12, per Shruti: "Video + Reminder" is now just "Video Invite" on the
-- sales panel and the booking panel. Rename the saved values.
UPDATE booking_field_overrides SET customer_choice_override = REPLACE(customer_choice_override, 'Video + Reminder', 'Video Invite')
 WHERE customer_choice_override LIKE '%Video + Reminder%';
UPDATE booking_field_overrides SET assigned_value = REPLACE(assigned_value, 'Video + Reminder', 'Video Invite')
 WHERE assigned_value LIKE '%Video + Reminder%';
UPDATE lead_sales_playbook SET requirements = CAST(REPLACE(requirements::text, 'Video + Reminder', 'Video Invite') AS JSONB)
 WHERE requirements::text LIKE '%Video + Reminder%';
