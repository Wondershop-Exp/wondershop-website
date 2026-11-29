-- 093: Slack meeting bot (2026-11-29, per Shruti — "help create a slack bot to book appointments for
-- lead discussions meetings. create a google invite"). One row per Slack thread the bot answered:
-- the lead, the Google Calendar event (so a reply can move / cancel it) or what it is still waiting
-- for (which lead / day / time). Applied on startup (db_ensure.py).
CREATE TABLE IF NOT EXISTS slack_meeting_posts (
    channel     VARCHAR(40) NOT NULL,
    ts          VARCHAR(40) NOT NULL,
    lead_id     INTEGER,
    event_id    VARCHAR(200),
    pending     JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (channel, ts)
);
