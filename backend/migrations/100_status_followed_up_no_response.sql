-- 2026-12-13, per Shruti: "Followed up and did not respond" lead status.
ALTER TABLE leads DROP CONSTRAINT IF EXISTS leads_status_check;
ALTER TABLE leads ADD CONSTRAINT leads_status_check CHECK (status IN (
    'New', 'Unanswered', 'Initial Discussions Done', 'Proposal Sent', 'Negotiations Ongoing',
    'Not Interested', 'DND', 'Did not Enquire', 'Cancelled', 'Re-engage later',
    'Followed up and did not respond'
));
